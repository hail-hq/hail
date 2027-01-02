package cmd

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"

	"github.com/google/uuid"
	openapi_types "github.com/oapi-codegen/runtime/types"
	"github.com/spf13/cobra"

	"github.com/hail-hq/hail/cli/internal/client"
)

// callFlags are the values bound by `hail call` — kept as a struct so the test
// suite can poke individual fields without leaking cobra wiring.
type callFlags struct {
	consentFlags
	prompt           string
	llmURL           string
	llmKey           string
	llmModel         string
	from             string
	firstMessage     string
	language         string
	aiDisclosure     bool
	recordingEnabled bool
	leaveVoicemail   bool
	followLanguage   bool
	tools            []string
	agent            string
	context          string
	idempotencyKey   string
}

// newCallCmd builds the `call` command tree.
//
// Cobra layout: option 1 — the parent itself takes a phone-number positional
// argument (`hail call +1...`) and ALSO hosts sibling subcommands `status`
// and `list`. Cobra dispatches to a matching subcommand when args[0] equals
// its name; otherwise the parent's RunE handles the placement. Phone numbers
// begin with `+`, never colliding with `status`/`list`, so the disambiguation
// is unambiguous in practice and the existing `hail call <num>` invocation in
// the README + test suite keeps working unchanged.
//
// Tailing graduated to a top-level `hail tail` because the universal-comms
// roadmap (SMS, email) has events flowing through one stream, not per call.
func newCallCmd(opts *Options) *cobra.Command {
	f := &callFlags{}

	cmd := &cobra.Command{
		Use:   "call <to-number>",
		Short: "Place an outbound phone call (or use a subcommand)",
		Long: `hail call — place an outbound phone call

Provide either:
  --prompt <text>            (mode A — Hail's bundled fallback LLM)

or:
  --agent <agent-id>         (a saved agent; its settings fill what you leave out)

or all three of:
  --llm-url, --llm-key, --llm-model   (mode B — bring your own OpenAI-compatible endpoint)

At least one is required. Supply both to run your prompt on your own
endpoint — it receives Hail's voice preamble plus your prompt.

To stream events across the whole org, see ` + "`hail tail`" + ` (top-level);
for one call, ` + "`hail call tail <id>`" + ` is sugar over the same loop.

Example (minimal):
  hail call +15551234567 --prompt "You are a scheduling assistant." --recipient-consent

Example (a new lead, with a saved agent):
  hail call +15551234567 --agent <agent-id> \
    --context "Sam Lee asked about teeth whitening on the website form." \
    --message-type marketing --consent-source "website form" --recipient-consent`,
		Args:    argsOrHelp(1, "<to-number>"),
		PreRunE: requireMarkedFlags,
		RunE: func(cmd *cobra.Command, args []string) error {
			return runCall(cmd, opts, f, args[0])
		},
	}

	cmd.Flags().StringVar(&f.prompt, "prompt", "", "System prompt for the agent; with --agent it replaces the saved instructions (to add details, use --context) — one of --prompt/--agent/--llm-* required (mode A)")
	cmd.Flags().StringVar(&f.llmURL, "llm-url", "", "OpenAI-compatible base URL — one of --prompt/--agent/--llm-* required (mode B)")
	cmd.Flags().StringVar(&f.llmKey, "llm-key", "", "API key for the endpoint — one of --prompt/--agent/--llm-* required (mode B)")
	cmd.Flags().StringVar(&f.llmModel, "llm-model", "", "Model name — one of --prompt/--agent/--llm-* required (mode B)")
	cmd.Flags().StringVar(&f.from, "from", "", "Your number to call from (default: your oldest active number that can place calls; with none, free trial calls go only to your own phone verified with a code)")
	cmd.Flags().StringVar(&f.firstMessage, "first-message", "", "Opening line, spoken after the AI disclosure line when it is on; omitted, the agent usually writes a short opening after pickup")
	cmd.Flags().StringVar(&f.language, "language", "", "Spoken language for the call, lowercase ISO 639-1 (e.g. da); one of the 39 supported codes, see https://hail.so/docs/languages; default: the workspace TTS language, then English")
	cmd.Flags().BoolVar(&f.aiDisclosure, "ai-disclosure", true, "Speak the AI self-disclosure line first on the call; --ai-disclosure=false skips it (your responsibility — disclosure laws may require it)")
	cmd.Flags().BoolVar(&f.followLanguage, "follow-caller-language", false, "Answer in the caller's language when they switch to another one the call can hear and speak, see hail.so/docs/languages; --follow-caller-language=false keeps the call in its language. Omit it to follow the agent, then the workspace (off unless turned on)")
	cmd.Flags().BoolVar(&f.recordingEnabled, "recording", false, "Record the call with --recording, or not with --recording=false. Omit it to follow the agent, then the workspace. Recording is included in the call price.")
	cmd.Flags().BoolVar(&f.leaveVoicemail, "leave-voicemail", true, "Leave a short message if the call reaches voicemail; --leave-voicemail=false hangs up without one. Omit it to follow the agent (on by default)")
	cmd.Flags().StringSliceVar(&f.tools, "tools", nil, "Agent tools to allow (comma-separated or repeated); omit for all available, 'none' to keep only the tools every call needs")
	cmd.Flags().StringVar(&f.agent, "agent", "", "Saved agent ID — its instructions, greeting, voice and tools fill what you leave out; one of --prompt/--agent/--llm-* required")
	cmd.Flags().StringVar(&f.context, "context", "", "Details for this call only, such as who you call and why; added after the instructions as facts")
	cmd.Flags().StringVar(&f.idempotencyKey, "idempotency-key", "", "Defaults to a fresh UUID")
	f.registerConsentFlags(cmd, "call")
	markOneOfRequired(cmd, "mode", "prompt", "agent", "llm-url", "llm-key", "llm-model")

	cmd.AddCommand(newCallStatusCmd(opts))
	cmd.AddCommand(newCallListCmd(opts))
	cmd.AddCommand(newCallTailCmd(opts))
	cmd.AddCommand(newCallSuppressionsCmd(opts))
	cmd.AddCommand(newCallSettingsCmd(opts))

	return cmd
}

func runCall(cmd *cobra.Command, opts *Options, f *callFlags, toNumber string) error {
	consentObtainedAt, err := f.validateConsent(cmd)
	if err != nil {
		return err
	}
	if err := validateMode(cmd, f); err != nil {
		return err
	}
	ctx := cmd.Context()

	body := client.CallCreate{
		To:           toNumber,
		SystemPrompt: strPtr(f.prompt),
		From:         strPtr(f.from),
		FirstMessage: strPtr(f.firstMessage),
	}
	if f.language != "" {
		vc := &client.VoiceConfig{}
		lang := client.VoiceConfigLanguage(f.language)
		vc.Language = &lang
		body.VoiceConfig = vc
	}
	if cmd.Flags().Changed("recording") {
		body.RecordingEnabled = &f.recordingEnabled
	}
	if cmd.Flags().Changed("ai-disclosure") {
		body.AiDisclosure = &f.aiDisclosure
	}
	if cmd.Flags().Changed("leave-voicemail") {
		body.LeaveVoicemail = &f.leaveVoicemail
	}
	if cmd.Flags().Changed("follow-caller-language") {
		body.FollowCallerLanguage = &f.followLanguage
	}
	if cmd.Flags().Changed("tools") {
		// [] keeps only the tools every call needs; the sentinel word "none" maps to []
		// because cobra cannot express an empty list on the command line.
		tools := f.tools
		if len(tools) == 1 && tools[0] == "none" {
			tools = []string{}
		}
		body.Tools = &tools
	}
	if f.agent != "" {
		id, err := uuid.Parse(f.agent)
		if err != nil {
			return helpAndFail(cmd, "--agent must be an agent ID (a UUID)")
		}
		agentID := openapi_types.UUID(id)
		body.AgentId = &agentID
	}
	if f.context != "" {
		body.Context = strPtr(f.context)
	}
	if f.llmURL != "" {
		body.Llm = &client.LLMConfig{
			BaseUrl: f.llmURL,
			ApiKey:  f.llmKey,
			Model:   f.llmModel,
		}
	}

	body.RecipientConsent = f.recipientConsent
	if f.consentSource != "" {
		body.ConsentSource = strPtr(f.consentSource)
	}
	body.ConsentObtainedAt = consentObtainedAt
	if f.messageType != "" {
		mt := client.CallCreateMessageType(f.messageType)
		body.MessageType = &mt
	}

	apiClient, err := opts.newClientWithIdempotency(f.idempotencyKey)
	if err != nil {
		return err
	}

	resp, err := apiClient.CreateCallV1CallsPostWithResponse(ctx, &client.CreateCallV1CallsPostParams{}, body)
	if err != nil {
		return fmt.Errorf("call API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusCreated || resp.JSON201 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}

	return printCall(opts, resp.JSON201)
}

// validateMode enforces that at least one of mode A or mode B is in play.
// The two combine: --prompt alongside --llm-* runs the caller's prompt on
// the caller's endpoint. The --llm-* flags stay all-or-none.
func validateMode(cmd *cobra.Command, f *callFlags) error {
	hasPrompt := f.prompt != ""
	hasAnyLLM := f.llmURL != "" || f.llmKey != "" || f.llmModel != ""
	hasFullLLM := f.llmURL != "" && f.llmKey != "" && f.llmModel != ""

	if !hasPrompt && !hasAnyLLM && f.agent == "" {
		return helpAndFail(cmd, "must provide --prompt, --agent, or all of --llm-url --llm-key --llm-model")
	}
	if hasAnyLLM && !hasFullLLM {
		return helpAndFail(cmd, "--llm-url, --llm-key, and --llm-model must all be supplied together")
	}
	return nil
}

func authEditor(key string) client.RequestEditorFn {
	return func(_ context.Context, req *http.Request) error {
		req.Header.Set("Authorization", "Bearer "+key)
		return nil
	}
}

func idempotencyEditor(key string) client.RequestEditorFn {
	return func(_ context.Context, req *http.Request) error {
		// Only attach to mutating requests; oapi-codegen has no metadata for
		// http method intent so we gate on POST/PUT/PATCH/DELETE.
		switch req.Method {
		case http.MethodPost, http.MethodPut, http.MethodPatch, http.MethodDelete:
			req.Header.Set("Idempotency-Key", key)
		}
		return nil
	}
}

// apiError translates a non-success response into a CLI-facing error. On 422
// the body is parsed as HTTPValidationError and detail messages are joined;
// otherwise we include the body when small or fall back to the status code.
func apiError(status int, body []byte) error {
	if status == http.StatusUnprocessableEntity {
		var v client.HTTPValidationError
		if err := json.Unmarshal(body, &v); err == nil && v.Detail != nil && len(*v.Detail) > 0 {
			msgs := make([]string, 0, len(*v.Detail))
			for _, d := range *v.Detail {
				msgs = append(msgs, d.Msg)
			}
			return fmt.Errorf("API error %d: %s", status, strings.Join(msgs, "; "))
		}
	}
	if len(body) > 0 && len(body) < 1024 {
		return fmt.Errorf("API error %d: %s", status, string(body))
	}
	return fmt.Errorf("API error %d", status)
}

// printCall renders the success response in either JSON or human form.
//
// JSON output marshals the parsed CallResponse rather than echoing the raw
// server bytes, so output is stable across server-side whitespace changes.
func printCall(opts *Options, call *client.CallResponse) error {
	if opts.JSON {
		return printJSON(opts.Stdout, call)
	}

	fmt.Fprintf(opts.Stdout, "✓ Call queued: %s\n", call.Id.String())
	fmt.Fprintf(opts.Stdout, "  From:    %s\n", call.FromE164)
	fmt.Fprintf(opts.Stdout, "  To:      %s\n", call.ToE164)
	fmt.Fprintf(opts.Stdout, "  Status:  %s\n", string(call.Status))
	fmt.Fprintf(opts.Stdout, "  Track:   hail call status %s\n", call.Id.String())
	return nil
}
