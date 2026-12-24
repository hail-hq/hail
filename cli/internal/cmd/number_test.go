package cmd

import (
	"encoding/json"
	"io"
	"mime"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"
	openapi_types "github.com/oapi-codegen/runtime/types"

	"github.com/hail-hq/hail/cli/internal/client"
)

func samplePhoneNumber(idStr, e164 string, caps []string) client.PhoneNumberResponse {
	id := openapi_types.UUID(uuid.MustParse(idStr))
	return client.PhoneNumberResponse{
		Id:                id,
		E164:              e164,
		CountryCode:       "US",
		NumberType:        "local",
		Capabilities:      caps,
		ProvisioningState: "active",
		IsDedicated:       true,
	}
}

// acquireServer answers POST /v1/numbers/quotes with the given offers and
// POST /v1/numbers with the given phone number, recording each request body.
type acquireServer struct {
	*httptest.Server
	quoteBody []byte
	buyBody   []byte
	buyKey    string
	quotes    int32
	buys      int32
}

func newAcquireServer(t *testing.T, offers []client.QuoteOffer, bought client.PhoneNumberResponse) *acquireServer {
	t.Helper()
	as := &acquireServer{}
	as.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1/numbers/quotes":
			atomic.AddInt32(&as.quotes, 1)
			as.quoteBody = body
			w.WriteHeader(http.StatusOK)
			_ = json.NewEncoder(w).Encode(client.NumberQuotesResponse{
				Offers:    offers,
				ExpiresAt: time.Now().Add(10 * time.Minute),
			})
		case "/v1/numbers":
			atomic.AddInt32(&as.buys, 1)
			as.buyBody = body
			as.buyKey = r.Header.Get("Idempotency-Key")
			w.WriteHeader(http.StatusCreated)
			_ = json.NewEncoder(w).Encode(bought)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	t.Cleanup(as.Close)
	return as
}

func sampleOffer(quoteID string, monthly, setup int, readiness string) client.QuoteOffer {
	id := openapi_types.UUID(uuid.MustParse(quoteID))
	return client.QuoteOffer{
		Capabilities: []string{"voice", "sms"},
		CountryCode:  "US",
		E164:         strPtr("+14155550000"),
		MonthlyCents: monthly,
		NumberType:   "local",
		QuoteId:      &id,
		Readiness:    client.QuoteOfferReadiness(readiness),
		SetupCents:   setup,
	}
}

const (
	quoteExpensive = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
	quoteCheap     = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
	quoteNotReady  = "cccccccc-cccc-cccc-cccc-cccccccccccc"
)

func TestNumberAcquire_BuysTheCheapestReadyOffer(t *testing.T) {
	bought := samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+14155551234", []string{"voice", "sms"})
	srv := newAcquireServer(t, []client.QuoteOffer{
		sampleOffer(quoteNotReady, 10, 0, "verification_required"),
		sampleOffer(quoteExpensive, 200, 0, "ready"),
		sampleOffer(quoteCheap, 100, 50, "ready"),
	}, bought)

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "acquire", "--country", "US",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.quotes != 1 || srv.buys != 1 {
		t.Fatalf("quotes=%d buys=%d, want 1 and 1", srv.quotes, srv.buys)
	}
	var quote client.NumberQuoteRequest
	if err := json.Unmarshal(srv.quoteBody, &quote); err != nil {
		t.Fatalf("quote body: %v; raw=%s", err, srv.quoteBody)
	}
	if quote.CountryCode != "US" || len(quote.Capabilities) != 2 {
		t.Fatalf("quote request = %+v", quote)
	}
	if quote.NumberType == nil || *quote.NumberType != "local" {
		t.Fatalf("quote NumberType = %v", quote.NumberType)
	}
	var body client.NumberAcquireRequest
	if err := json.Unmarshal(srv.buyBody, &body); err != nil {
		t.Fatalf("buy body: %v; raw=%s", err, srv.buyBody)
	}
	if body.QuoteId.String() != quoteCheap {
		t.Fatalf("bought quote %s, want the cheapest ready offer %s", body.QuoteId, quoteCheap)
	}
	if body.CountryCode != "US" {
		t.Fatalf("CountryCode = %q", body.CountryCode)
	}
	if srv.buyKey == "" {
		t.Fatal("Idempotency-Key header missing on the purchase")
	}
	if !strings.Contains(stdout, "+14155551234") || !strings.Contains(stdout, "voice, sms") {
		t.Errorf("stdout = %q", stdout)
	}
}

func TestNumberAcquire_SkipsAByRequestOffer(t *testing.T) {
	bought := samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+14155551234", []string{"voice", "sms"})
	byRequest := sampleOffer(quoteNotReady, 10, 0, "ready")
	byRequest.E164 = nil
	yes := true
	byRequest.ByRequest = &yes
	srv := newAcquireServer(t, []client.QuoteOffer{byRequest, sampleOffer(quoteCheap, 100, 0, "ready")}, bought)

	if _, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "acquire", "--country", "US",
	); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var body client.NumberAcquireRequest
	if err := json.Unmarshal(srv.buyBody, &body); err != nil {
		t.Fatalf("buy body: %v; raw=%s", err, srv.buyBody)
	}
	if body.QuoteId.String() != quoteCheap {
		t.Fatalf("bought quote %s, want %s (a by-request offer is never bought)", body.QuoteId, quoteCheap)
	}
}

func TestNumberAcquire_TypeAndCapabilitiesReachTheQuote(t *testing.T) {
	bought := samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+18005551234", []string{"voice"})
	srv := newAcquireServer(t, []client.QuoteOffer{sampleOffer(quoteCheap, 100, 0, "ready")}, bought)

	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "acquire", "--country", "US", "--type", "toll_free", "--voice-only",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var quote client.NumberQuoteRequest
	if err := json.Unmarshal(srv.quoteBody, &quote); err != nil {
		t.Fatalf("quote body: %v", err)
	}
	if quote.NumberType == nil || *quote.NumberType != "toll_free" {
		t.Fatalf("quote NumberType = %v", quote.NumberType)
	}
	if quote.Provider != nil {
		t.Fatalf("quote sent a carrier: %v", *quote.Provider)
	}
	if len(quote.Capabilities) != 1 || quote.Capabilities[0] != "voice" {
		t.Fatalf("quote Capabilities = %v", quote.Capabilities)
	}
	var body client.NumberAcquireRequest
	if err := json.Unmarshal(srv.buyBody, &body); err != nil {
		t.Fatalf("buy body: %v", err)
	}
	if body.Provider != nil {
		t.Fatalf("buy sent a carrier: %v", *body.Provider)
	}
}

func TestNumberAcquire_QuoteIDSkipsTheQuoteRequest(t *testing.T) {
	bought := samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+14155551234", []string{"voice", "sms"})
	srv := newAcquireServer(t, nil, bought)

	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "acquire", "--country", "US", "--quote-id", quoteExpensive,
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.quotes != 0 || srv.buys != 1 {
		t.Fatalf("quotes=%d buys=%d, want 0 and 1", srv.quotes, srv.buys)
	}
	var body client.NumberAcquireRequest
	if err := json.Unmarshal(srv.buyBody, &body); err != nil {
		t.Fatalf("buy body: %v", err)
	}
	if body.QuoteId.String() != quoteExpensive {
		t.Fatalf("QuoteId = %s", body.QuoteId)
	}
	if body.Provider != nil {
		t.Fatalf("buy sent a carrier: %v", *body.Provider)
	}
}

func TestNumberAcquire_ExpectedTotalCentsIsSentOnlyWhenSet(t *testing.T) {
	bought := samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+14155551234", []string{"voice", "sms"})
	env := func(srv *acquireServer) map[string]string {
		return map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL}
	}

	with := newAcquireServer(t, nil, bought)
	if _, _, err := runRoot(t, env(with),
		"numbers", "acquire", "--country", "US", "--quote-id", quoteCheap, "--expected-total-cents", "150",
	); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var body client.NumberAcquireRequest
	if err := json.Unmarshal(with.buyBody, &body); err != nil {
		t.Fatalf("buy body: %v", err)
	}
	if body.ExpectedTotalCents == nil || *body.ExpectedTotalCents != 150 {
		t.Fatalf("ExpectedTotalCents = %v, want 150", body.ExpectedTotalCents)
	}

	without := newAcquireServer(t, nil, bought)
	if _, _, err := runRoot(t, env(without),
		"numbers", "acquire", "--country", "US", "--quote-id", quoteCheap,
	); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if strings.Contains(string(without.buyBody), "expected_total_cents") {
		t.Fatalf("body sent expected_total_cents without the flag: %s", without.buyBody)
	}
}

func TestNumberAcquire_NoReadyOfferDoesNotBuy(t *testing.T) {
	bought := samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+14155551234", []string{"voice"})
	srv := newAcquireServer(t, []client.QuoteOffer{sampleOffer(quoteNotReady, 100, 0, "verification_required")}, bought)

	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "acquire", "--country", "US",
	)
	if err == nil || !strings.Contains(err.Error(), "no number ready to buy") ||
		!strings.Contains(err.Error(), "hail numbers quotes --country US --type local") {
		t.Fatalf("err = %v", err)
	}
	if srv.buys != 0 {
		t.Errorf("expected no purchase, got %d", srv.buys)
	}
}

func TestNumberAcquire_AllByRequestSaysAskSupport(t *testing.T) {
	bought := samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+14155551234", []string{"voice"})
	yes := true
	ready := sampleOffer(quoteCheap, 100, 0, "ready")
	ready.E164, ready.ByRequest = nil, &yes
	blocked := sampleOffer(quoteNotReady, 100, 0, "verification_required")
	blocked.E164, blocked.ByRequest = nil, &yes
	srv := newAcquireServer(t, []client.QuoteOffer{ready, blocked}, bought)

	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "acquire", "--country", "DE",
	)
	if err == nil || !strings.Contains(err.Error(), "set up by our team") || !strings.Contains(err.Error(), "ask support") {
		t.Fatalf("err = %v", err)
	}
	if srv.buys != 0 {
		t.Errorf("expected no purchase, got %d", srv.buys)
	}
}

func TestNumberAcquire_MissingCountryFailsBeforeNetwork(t *testing.T) {
	srv := newFakeServer(t, http.StatusCreated, samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+14155551234", []string{"voice"}))

	_, stderr, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "acquire",
	)
	if err == nil {
		t.Fatal("expected error on missing --country")
	}
	if !strings.Contains(stderr, `required flag(s) "country" not set`) {
		t.Errorf("stderr missing reason: %q", stderr)
	}
	if hits := atomic.LoadInt32(&srv.hits); hits != 0 {
		t.Errorf("expected 0 HTTP calls, got %d", hits)
	}
}

func TestNumberAcquire_RejectsBadFlagsBeforeNetwork(t *testing.T) {
	srv := newFakeServer(t, http.StatusCreated, samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+14155551234", []string{"voice"}))

	for _, extra := range [][]string{
		{"--type", "satellite"},
		{"--provider", "twilio"},
		{"--quote-id", "not-a-uuid"},
		{"--voice-only", "--sms-only"},
	} {
		args := append([]string{"numbers", "acquire", "--country", "US"}, extra...)
		_, _, err := runRoot(t,
			map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
			args...,
		)
		if err == nil {
			t.Errorf("expected error for %v", extra)
		}
	}
	if hits := atomic.LoadInt32(&srv.hits); hits != 0 {
		t.Errorf("server should not have been hit, got %d", hits)
	}
}

func TestNumberList_RendersTable(t *testing.T) {
	items := []client.PhoneNumberResponse{
		samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+15551110001", []string{"voice", "sms"}),
		samplePhoneNumber("22222222-2222-2222-2222-222222222221", "+15551110002", []string{"voice"}),
	}
	srv := newFakeServer(t, http.StatusOK, client.PhoneNumberListResponse{Items: items})

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "list",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.lastReq.URL.Path != "/v1/numbers" {
		t.Fatalf("unexpected path: %s", srv.lastReq.URL.Path)
	}
	for _, want := range []string{"ID", "E164", "TYPE", "CAPABILITIES", "STATE", "+15551110001", "+15551110002"} {
		if !strings.Contains(stdout, want) {
			t.Errorf("missing %q in stdout:\n%s", want, stdout)
		}
	}
}

func TestNumberList_Empty(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, client.PhoneNumberListResponse{Items: nil})

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "list",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !strings.Contains(stdout, "(no numbers)") {
		t.Errorf("expected empty-state message, got: %q", stdout)
	}
}

func TestNumberGet_HappyPath(t *testing.T) {
	resp := samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+14155551234", []string{"voice", "sms"})
	srv := newFakeServer(t, http.StatusOK, resp)

	// Full UUID short-circuits prefix resolution — no list roundtrip.
	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "get", resp.Id.String(),
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.lastReq.Method != http.MethodGet || srv.lastReq.URL.Path != "/v1/numbers/"+resp.Id.String() {
		t.Fatalf("unexpected route: %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
	}
	if !strings.Contains(stdout, "+14155551234") {
		t.Errorf("stdout missing number: %q", stdout)
	}
	if strings.Contains(stdout, "Messaging:") {
		t.Errorf("stdout shows a carrier messaging id: %q", stdout)
	}
}

func TestNumberGet_RejectsBadShape(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+14155551234", []string{"voice"}))

	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "get", "xyz",
	)
	if err == nil {
		t.Fatal("expected error on malformed id")
	}
	if hits := atomic.LoadInt32(&srv.hits); hits != 0 {
		t.Errorf("expected 0 HTTP calls for malformed input, got %d", hits)
	}
}

func TestNumberEnableSms_HappyPath(t *testing.T) {
	resp := samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+14155551234", []string{"voice", "sms"})
	srv := newFakeServer(t, http.StatusOK, resp)

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "enable-sms", resp.Id.String(),
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.lastReq.Method != http.MethodPost || srv.lastReq.URL.Path != "/v1/numbers/"+resp.Id.String()+"/enable-sms" {
		t.Fatalf("unexpected route: %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
	}
	if strings.Contains(stdout, "Messaging:") {
		t.Errorf("stdout shows a carrier messaging id: %q", stdout)
	}
}

func TestNumberGet_JSONOutput(t *testing.T) {
	resp := samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+14155551234", []string{"voice", "sms"})
	srv := newFakeServer(t, http.StatusOK, resp)

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"--json", "numbers", "get", resp.Id.String(),
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var got client.PhoneNumberResponse
	if err := json.Unmarshal([]byte(stdout), &got); err != nil {
		t.Fatalf("stdout is not valid JSON: %v\n%s", err, stdout)
	}
	if got.Id != resp.Id {
		t.Errorf("Id = %v", got.Id)
	}
}

func registerSmsParts(t *testing.T, extra ...string) (map[string]string, string) {
	t.Helper()
	var gotParts map[string]string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/verifications" || r.Method != http.MethodPost {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		_, params, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
		if err != nil {
			t.Errorf("content type: %v", err)
		}
		mr := multipart.NewReader(r.Body, params["boundary"])
		gotParts = map[string]string{}
		for {
			p, err := mr.NextPart()
			if err != nil {
				break
			}
			b, _ := io.ReadAll(p)
			gotParts[p.FormName()] = string(b)
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusCreated)
		_, _ = w.Write([]byte(`{"id":"11111111-1111-1111-1111-111111111111","state":"awaiting_review","purpose":"sms","country_code":"US","number_type":"local","subject_type":"business","created_at":"2026-10-13T00:00:00Z","updated_at":"2026-10-13T00:00:00Z"}`))
	}))
	t.Cleanup(srv.Close)

	args := append([]string{
		"numbers", "register-sms", "--subject-type", "business",
		"--field", "legal_name=Acme Inc", "--field", "ein=12-3456789",
		"--address", "city=Austin",
	}, extra...)
	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		args...,
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	return gotParts, stdout
}

func TestNumberRegisterSms_PostsPurposeSmsMultipart(t *testing.T) {
	gotParts, stdout := registerSmsParts(t)
	for _, part := range []string{"provider", "number_id"} {
		if _, ok := gotParts[part]; ok {
			t.Errorf("%s part sent unasked: %q", part, gotParts[part])
		}
	}
	tests := []struct{ part, want string }{
		{"purpose", "sms"},
		{"country_code", "US"},
		{"number_type", "local"},
		{"subject_type", "business"},
	}
	for _, tc := range tests {
		if gotParts[tc.part] != tc.want {
			t.Errorf("part %s = %q, want %q", tc.part, gotParts[tc.part], tc.want)
		}
	}
	var fields map[string]string
	if err := json.Unmarshal([]byte(gotParts["fields"]), &fields); err != nil || fields["ein"] != "12-3456789" {
		t.Errorf("fields part = %q (%v)", gotParts["fields"], err)
	}
	if !strings.Contains(gotParts["address"], `"country_code":"US"`) || !strings.Contains(gotParts["address"], `"city":"Austin"`) {
		t.Errorf("address part = %q", gotParts["address"])
	}
	if !strings.Contains(stdout, "awaiting_review") {
		t.Errorf("stdout = %q", stdout)
	}
}

func TestNumberRegisterSms_NumberIDFlagSendsPart(t *testing.T) {
	const nid = "22222222-2222-2222-2222-222222222222"
	gotParts, _ := registerSmsParts(t, "--number-id", nid)
	if gotParts["number_id"] != nid {
		t.Errorf("number_id part = %q, want %s", gotParts["number_id"], nid)
	}
}

func TestNumberConfirmSms_PostsTheCode(t *testing.T) {
	const vid = "11111111-1111-1111-1111-111111111111"
	tests := []struct {
		name     string
		code     string
		wantBody string
	}{
		{"digits", "482913", `{"code":"482913"}`},
		{"trimmed", " 4829 ", `{"code":"4829"}`},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			var gotPath, gotBody string
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				gotPath = r.Method + " " + r.URL.Path
				b, _ := io.ReadAll(r.Body)
				gotBody = strings.TrimSpace(string(b))
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(`{"id":"` + vid + `","state":"submitted","purpose":"sms","country_code":"US","number_type":"local","subject_type":"person","created_at":"2026-10-13T00:00:00Z","updated_at":"2026-10-13T00:00:00Z"}`))
			}))
			t.Cleanup(srv.Close)
			stdout, _, err := runRoot(t,
				map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
				"numbers", "confirm-sms", vid, "--code", tc.code,
			)
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if gotPath != "POST /v1/verifications/"+vid+"/confirm" {
				t.Errorf("route = %q", gotPath)
			}
			if gotBody != tc.wantBody {
				t.Errorf("body = %q, want %q", gotBody, tc.wantBody)
			}
			if !strings.Contains(stdout, "submitted") {
				t.Errorf("stdout = %q", stdout)
			}
		})
	}
}

func TestNumberConfirmSms_RejectsBadInput(t *testing.T) {
	tests := []struct {
		name string
		args []string
	}{
		{"no code", []string{"numbers", "confirm-sms", "11111111-1111-1111-1111-111111111111"}},
		{"bad id", []string{"numbers", "confirm-sms", "xyz", "--code", "123456"}},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			srv := newFakeServer(t, http.StatusOK, nil)
			_, _, err := runRoot(t,
				map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
				tc.args...,
			)
			if err == nil {
				t.Fatal("expected error")
			}
			if hits := atomic.LoadInt32(&srv.hits); hits != 0 {
				t.Errorf("expected 0 HTTP calls, got %d", hits)
			}
		})
	}
}

func TestNumberCancelSms_DeletesTheVerification(t *testing.T) {
	const vid = "11111111-1111-1111-1111-111111111111"
	var gotRoute string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotRoute = r.Method + " " + r.URL.Path
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"` + vid + `","state":"cancelled","purpose":"sms","country_code":"US","number_type":"local","subject_type":"business","created_at":"2026-10-13T00:00:00Z","updated_at":"2026-10-13T00:00:00Z"}`))
	}))
	t.Cleanup(srv.Close)
	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "cancel-sms", vid,
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if gotRoute != "DELETE /v1/verifications/"+vid {
		t.Errorf("route = %q", gotRoute)
	}
	if !strings.Contains(stdout, "cancelled") {
		t.Errorf("stdout = %q", stdout)
	}
}

func TestNumberCancelSms_RejectsBadID(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, nil)
	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "cancel-sms", "xyz",
	)
	if err == nil {
		t.Fatal("expected error")
	}
	if hits := atomic.LoadInt32(&srv.hits); hits != 0 {
		t.Errorf("expected 0 HTTP calls, got %d", hits)
	}
}

func TestNumberAcquire_SubjectTypeIsSentOnlyWhenSet(t *testing.T) {
	bought := samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+447700900001", []string{"voice"})
	env := func(srv *acquireServer) map[string]string {
		return map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL}
	}

	with := newAcquireServer(t, nil, bought)
	if _, _, err := runRoot(t, env(with),
		"numbers", "acquire", "--country", "GB", "--quote-id", quoteCheap, "--subject-type", "business",
	); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var body client.NumberAcquireRequest
	if err := json.Unmarshal(with.buyBody, &body); err != nil {
		t.Fatalf("buy body: %v", err)
	}
	if body.SubjectType == nil || *body.SubjectType != "business" {
		t.Fatalf("SubjectType = %v, want business", body.SubjectType)
	}

	without := newAcquireServer(t, nil, bought)
	if _, _, err := runRoot(t, env(without),
		"numbers", "acquire", "--country", "GB", "--quote-id", quoteCheap,
	); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if strings.Contains(string(without.buyBody), "subject_type") {
		t.Fatalf("body sent subject_type without the flag: %s", without.buyBody)
	}

	bad := newAcquireServer(t, nil, bought)
	if _, _, err := runRoot(t, env(bad),
		"numbers", "acquire", "--country", "GB", "--quote-id", quoteCheap, "--subject-type", "company",
	); err == nil {
		t.Fatal("expected an error for --subject-type company")
	}
	if bad.buys != 0 {
		t.Errorf("expected no purchase, got %d", bad.buys)
	}
}

func TestNumberRegisterSms_RequiresSubjectType(t *testing.T) {
	srv := newFakeServer(t, http.StatusCreated, nil)
	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "register-sms", "--field", "ein=12-3456789",
	)
	if err == nil || !strings.Contains(err.Error(), "--subject-type is required") {
		t.Fatalf("err = %v", err)
	}
	if hits := atomic.LoadInt32(&srv.hits); hits != 0 {
		t.Errorf("expected 0 HTTP calls, got %d", hits)
	}
}

func TestNumberAcquire_VerificationIDIsSentAndNamePrinted(t *testing.T) {
	bought := samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+447700900001", []string{"voice"})
	business := client.PhoneNumberResponseSubjectType("business")
	name := "Acme Ltd"
	vid := openapi_types.UUID(uuid.MustParse("3c9a7d10-0000-4000-8000-000000000001"))
	bought.SubjectType, bought.SubjectName, bought.VerificationId = &business, &name, &vid
	srv := newAcquireServer(t, nil, bought)
	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "acquire", "--country", "GB", "--quote-id", quoteCheap,
		"--verification-id", vid.String(),
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var body client.NumberAcquireRequest
	if err := json.Unmarshal(srv.buyBody, &body); err != nil {
		t.Fatalf("buy body: %v", err)
	}
	if body.VerificationId == nil || *body.VerificationId != vid {
		t.Fatalf("VerificationId = %v, want %s", body.VerificationId, vid)
	}
	if !strings.Contains(stdout, "Verified for: Acme Ltd (company)") {
		t.Errorf("stdout = %q", stdout)
	}

	bad := newAcquireServer(t, nil, bought)
	if _, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": bad.URL},
		"numbers", "acquire", "--country", "GB", "--quote-id", quoteCheap,
		"--verification-id", "nope",
	); err == nil {
		t.Fatal("expected an error for a bad --verification-id")
	}
	if bad.buys != 0 {
		t.Errorf("expected no purchase, got %d", bad.buys)
	}
}

func TestNumberGet_PrintsVerifiedName(t *testing.T) {
	resp := samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+447700900001", []string{"voice"})
	person := client.PhoneNumberResponseSubjectType("person")
	name := "Ada Lovelace"
	resp.SubjectType, resp.SubjectName = &person, &name
	srv := newFakeServer(t, http.StatusOK, resp)
	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "get", resp.Id.String(),
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !strings.Contains(stdout, "Verified for: Ada Lovelace (person)") {
		t.Errorf("stdout = %q", stdout)
	}
}

func TestNumberQuotes_PrintsOffersAndVerifications(t *testing.T) {
	bought := samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+447700900001", []string{"voice"})
	offer := sampleOffer(quoteCheap, 125, 50, "ready")
	offer.NumberType = "mobile"
	name := "Acme Ltd"
	named := client.OfferVerification{
		Id:          openapi_types.UUID(uuid.MustParse("3c9a7d10-0000-4000-8000-000000000001")),
		State:       "approved",
		SubjectType: "business",
		SubjectName: &name,
	}
	nameless := client.OfferVerification{
		Id:          openapi_types.UUID(uuid.MustParse("3c9a7d10-0000-4000-8000-000000000002")),
		State:       "submitted",
		SubjectType: "person",
	}
	offer.Verifications = &[]client.OfferVerification{named, nameless}
	other := sampleOffer(quoteNotReady, 100, 0, "verification_required")
	again := true
	other.Reverification = &again
	srv := newAcquireServer(t, []client.QuoteOffer{offer, other}, bought)
	env := map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL}

	stdout, _, err := runRoot(t, env,
		"numbers", "quotes", "--country", "GB", "--type", "mobile", "--voice-only",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.buys != 0 {
		t.Fatalf("quotes must not buy, got %d purchases", srv.buys)
	}
	var quote client.NumberQuoteRequest
	if err := json.Unmarshal(srv.quoteBody, &quote); err != nil {
		t.Fatalf("quote body: %v", err)
	}
	if quote.CountryCode != "GB" || quote.NumberType == nil || *quote.NumberType != "mobile" ||
		len(quote.Capabilities) != 1 || quote.Capabilities[0] != "voice" {
		t.Fatalf("quote request = %+v", quote)
	}
	for _, want := range []string{
		"+14155550000", "mobile", "$1.25/mo + $0.50 setup", "ready", "quote " + quoteCheap,
		"verification 3c9a7d10-0000-4000-8000-000000000001  Acme Ltd  company  approved",
		"verification 3c9a7d10-0000-4000-8000-000000000002  (no name)  person  submitted",
		"verification_required (requires re-verification)  quote " + quoteNotReady,
	} {
		if !strings.Contains(stdout, want) {
			t.Errorf("stdout missing %q:\n%s", want, stdout)
		}
	}

	stdout, _, err = runRoot(t, env, "numbers", "quotes", "--country", "GB", "--type", "mobile", "--json")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var got client.NumberQuotesResponse
	if err := json.Unmarshal([]byte(stdout), &got); err != nil {
		t.Fatalf("--json output is not the response: %v\n%s", err, stdout)
	}
	if len(got.Offers) != 2 || got.Offers[0].Verifications == nil || len(*got.Offers[0].Verifications) != 2 {
		t.Fatalf("--json offers = %+v", got.Offers)
	}
}

func TestNumberAcquire_VerificationIDErrorPointsAtQuotes(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnprocessableEntity)
		_, _ = w.Write([]byte(`{"detail":[{"loc":["body","verification_id"],"msg":"You have more than one verification for this number. Pass verification_id.","type":"value_error"}]}`))
	}))
	t.Cleanup(srv.Close)
	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "acquire", "--country", "GB", "--type", "mobile", "--quote-id", quoteCheap,
	)
	if err == nil || !strings.Contains(err.Error(), "Pass verification_id") ||
		!strings.Contains(err.Error(), "hail numbers quotes --country GB --type mobile") {
		t.Fatalf("err = %v", err)
	}
}

func TestNumberAcquire_HintWithoutTypeDoesNotGuessIt(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnprocessableEntity)
		_, _ = w.Write([]byte(`{"detail":[{"loc":["body","verification_id"],"msg":"Pass verification_id.","type":"value_error"}]}`))
	}))
	t.Cleanup(srv.Close)
	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "acquire", "--country", "GB", "--quote-id", quoteCheap, "--city", "New York",
	)
	want := "hail numbers quotes --country GB --type <local|mobile|toll_free|national> --city 'New York'"
	if err == nil || !strings.Contains(err.Error(), want) {
		t.Fatalf("err = %v", err)
	}
}

func TestNumberRegisterSms_PreservesSenderCountryAndEvidence(t *testing.T) {
	for _, country := range []string{"CA", "GB"} {
		t.Run(country, func(t *testing.T) {
			parts, _ := registerSmsParts(t, "--address", "country_code="+country,
				"--field", "sender_country="+country,
				"--field", "consent_methods=WEBSITE,PAPER",
				"--field", "paper_evidence_url=https://acme.org/blank.pdf")
			if parts["country_code"] != "US" {
				t.Fatalf("number country = %s", parts["country_code"])
			}
			var address, fields map[string]string
			if err := json.Unmarshal([]byte(parts["address"]), &address); err != nil {
				t.Fatal(err)
			}
			if err := json.Unmarshal([]byte(parts["fields"]), &fields); err != nil {
				t.Fatal(err)
			}
			if address["country_code"] != country || fields["sender_country"] != country {
				t.Fatalf("address=%v fields=%v", address, fields)
			}
			if fields["consent_methods"] != "WEBSITE,PAPER" || fields["paper_evidence_url"] != "https://acme.org/blank.pdf" {
				t.Fatalf("fields=%v", fields)
			}
		})
	}
}

func TestNumberRegisterSms_JSONPreservesRuntimeReadiness(t *testing.T) {
	response := map[string]any{
		"id":    "11111111-1111-1111-1111-111111111111",
		"state": "submitted", "purpose": "sms", "country_code": "US",
		"number_type": "local", "subject_type": "business",
		"created_at": "2026-10-13T00:00:00Z", "updated_at": "2026-10-13T00:00:00Z",
		"step": "runtime_setup", "campaign_accepted": true, "runtime_ready": false,
	}
	srv := newFakeServer(t, http.StatusCreated, response)
	stdout, _, err := runRoot(t, map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"--json", "numbers", "register-sms", "--subject-type", "business")
	if err != nil {
		t.Fatal(err)
	}
	var got map[string]any
	if err := json.Unmarshal([]byte(stdout), &got); err != nil {
		t.Fatal(err)
	}
	if got["step"] != "runtime_setup" || got["campaign_accepted"] != true || got["runtime_ready"] != false {
		t.Fatalf("readiness lost from JSON: %s", stdout)
	}
}

func TestNumberQuotes_DigitSearchFlagsReachTheQuote(t *testing.T) {
	srv := newAcquireServer(t, nil, client.PhoneNumberResponse{})
	env := map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL}

	for _, tc := range []struct {
		args                     []string
		contains, endsWith, e164 string
		areaCode                 string
	}{
		{args: []string{"--area-code", "415", "--ends-with", "2026"}, areaCode: "415", endsWith: "2026"},
		{args: []string{"--city", "London", "--contains", "777"}, contains: "777"},
		{args: []string{"--e164", "+14155550123"}, e164: "+14155550123"},
	} {
		args := append([]string{"numbers", "quotes", "--country", "US"}, tc.args...)
		if _, _, err := runRoot(t, env, args...); err != nil {
			t.Fatalf("%v: unexpected error: %v", tc.args, err)
		}
		var quote client.NumberQuoteRequest
		if err := json.Unmarshal(srv.quoteBody, &quote); err != nil {
			t.Fatalf("quote body: %v", err)
		}
		for _, field := range []struct {
			name      string
			got       *string
			want      string
			jsonField string
		}{
			{"contains", quote.Contains, tc.contains, `"contains"`},
			{"ends_with", quote.EndsWith, tc.endsWith, `"ends_with"`},
			{"e164", quote.E164, tc.e164, `"e164"`},
			{"area_code", quote.AreaCode, tc.areaCode, `"area_code"`},
		} {
			if field.want == "" {
				// An unset flag is left out of the body, not sent empty.
				if strings.Contains(string(srv.quoteBody), field.jsonField) {
					t.Errorf("%v: %s sent when unset: %s", tc.args, field.name, srv.quoteBody)
				}
				continue
			}
			if field.got == nil || *field.got != field.want {
				t.Errorf("%v: %s = %v, want %s", tc.args, field.name, field.got, field.want)
			}
		}
	}
}

func TestNumberAcquire_DigitSearchBuysTheMatch(t *testing.T) {
	bought := samplePhoneNumber("11111111-1111-1111-1111-111111111111", "+14155552026", []string{"voice", "sms"})
	srv := newAcquireServer(t, []client.QuoteOffer{sampleOffer(quoteCheap, 100, 0, "ready")}, bought)

	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "acquire", "--country", "US", "--area-code", "415", "--ends-with", "2026",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var quote client.NumberQuoteRequest
	if err := json.Unmarshal(srv.quoteBody, &quote); err != nil {
		t.Fatalf("quote body: %v", err)
	}
	if quote.EndsWith == nil || *quote.EndsWith != "2026" {
		t.Fatalf("quote EndsWith = %v", quote.EndsWith)
	}
	var body client.NumberAcquireRequest
	if err := json.Unmarshal(srv.buyBody, &body); err != nil {
		t.Fatalf("buy body: %v", err)
	}
	if body.QuoteId.String() != quoteCheap {
		t.Fatalf("bought quote %s", body.QuoteId)
	}
}

func TestNumberAcquire_EmptyDigitSearchSaysWhy(t *testing.T) {
	srv := newAcquireServer(t, nil, client.PhoneNumberResponse{})
	env := map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL}

	_, _, err := runRoot(t, env, "numbers", "acquire", "--country", "us", "--contains", "777")
	if err == nil || !strings.Contains(err.Error(), "no free number in US (local) has those digits now") {
		t.Fatalf("err = %v", err)
	}
	_, _, err = runRoot(t, env, "numbers", "acquire", "--country", "US", "--type", "mobile", "--e164", "+14155550123")
	if err == nil || !strings.Contains(err.Error(), "no mobile offer for +14155550123: it is no longer available, or --type") {
		t.Fatalf("err = %v", err)
	}
	if srv.buys != 0 {
		t.Fatalf("an empty search must not buy, got %d purchases", srv.buys)
	}
}

func TestNumberQuotes_RejectsBadDigitSearchBeforeNetwork(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, client.NumberQuotesResponse{})

	for _, tc := range []struct {
		extra []string
		want  string
	}{
		{[]string{"--contains", "7"}, "--contains must be 2 to 10 digits, such as 777"},
		{[]string{"--contains", "12345678901"}, "--contains must be 2 to 10 digits"},
		{[]string{"--ends-with", "20-26"}, "--ends-with must be 2 to 10 digits, such as 2026"},
		{[]string{"--contains", "777", "--ends-with", "2026"}, "send --contains or --ends-with, not both"},
		{[]string{"--e164", "+14155550123", "--area-code", "415"}, "send --e164 alone"},
		{[]string{"--e164", "+14155550123", "--city", "Phoenix"}, "send --e164 alone"},
		{[]string{"--e164", "+14155550123", "--region", "AZ"}, "send --e164 alone"},
		{[]string{"--e164", "+14155550123", "--ends-with", "2026"}, "send --e164 alone"},
	} {
		for _, verb := range []string{"quotes", "acquire"} {
			args := append([]string{"numbers", verb, "--country", "US"}, tc.extra...)
			_, stderr, err := runRoot(t,
				map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
				args...,
			)
			if err == nil || !strings.Contains(stderr, tc.want) {
				t.Errorf("%s %v: err = %v, stderr missing %q", verb, tc.extra, err, tc.want)
			}
		}
	}
	if hits := atomic.LoadInt32(&srv.hits); hits != 0 {
		t.Errorf("server should not have been hit, got %d", hits)
	}
}

func TestNumberQuotes_PrintsTheAPIRuleItBreaks(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnprocessableEntity)
		_, _ = w.Write([]byte(`{"detail":[{"loc":["body"],"msg":"Value error, send area_code with contains or ends_with only for US and CA numbers, with a 3-digit area code.","type":"value_error"}]}`))
	}))
	t.Cleanup(srv.Close)
	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "quotes", "--country", "GB", "--area-code", "020", "--contains", "777",
	)
	if err == nil || !strings.Contains(err.Error(), "only for US and CA numbers") {
		t.Fatalf("err = %v", err)
	}
}

func TestNumberAcquire_HintKeepsTheDigitSearch(t *testing.T) {
	srv := newAcquireServer(t, []client.QuoteOffer{sampleOffer(quoteNotReady, 100, 0, "verification_required")}, client.PhoneNumberResponse{})
	env := map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL}

	_, _, err := runRoot(t, env, "numbers", "acquire", "--country", "US", "--ends-with", "2026")
	want := "hail numbers quotes --country US --type local --ends-with 2026"
	if err == nil || !strings.Contains(err.Error(), want) {
		t.Fatalf("err = %v", err)
	}
	// One exact number that is not ready: another --type cannot help.
	_, _, err = runRoot(t, env, "numbers", "acquire", "--country", "US", "--e164", "+14155550123")
	if err == nil || !strings.Contains(err.Error(), "+14155550123 needs an approved verification") ||
		!strings.Contains(err.Error(), "hail numbers quotes --country US --type local --e164 +14155550123") ||
		strings.Contains(err.Error(), "try another --type") {
		t.Fatalf("err = %v", err)
	}
	if srv.buys != 0 {
		t.Fatalf("a number that is not ready must not be bought, got %d purchases", srv.buys)
	}
}

func TestNumberAcquire_QuoteIDRefusesDigitSearch(t *testing.T) {
	srv := newFakeServer(t, http.StatusCreated, client.PhoneNumberResponse{})

	for _, extra := range [][]string{
		{"--ends-with", "2026"}, {"--contains", "777"}, {"--e164", "+14155550123"},
	} {
		args := append([]string{"numbers", "acquire", "--country", "US", "--quote-id", quoteCheap}, extra...)
		_, stderr, err := runRoot(t,
			map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
			args...,
		)
		if err == nil || !strings.Contains(stderr, "--quote-id buys that one offer") {
			t.Errorf("%v: err = %v, stderr = %q", extra, err, stderr)
		}
	}
	if hits := atomic.LoadInt32(&srv.hits); hits != 0 {
		t.Errorf("server should not have been hit, got %d", hits)
	}
}
