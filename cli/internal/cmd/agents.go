package cmd

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"strings"
	"text/tabwriter"
	"unicode/utf8"

	"github.com/google/uuid"
	openapi_types "github.com/oapi-codegen/runtime/types"
	"github.com/spf13/cobra"

	"github.com/hail-hq/hail/cli/internal/client"
)

// newAgentsCmd builds the `agents` subtree.
//
// An agent is the saved brain a number answers with: instructions, greeting,
// AI line, voice, tools, limits. Numbers pick their agent with
// `hail numbers route`. Outbound calls with an agent go through the API,
// SDK or MCP (`agent_id`); `hail call` has no `--agent` flag yet.
func newAgentsCmd(opts *Options) *cobra.Command {
	cmd := &cobra.Command{
		Use:   "agents",
		Short: "Manage agents that answer calls and texts on your numbers",
		Long: `hail agents — the saved brains your numbers answer with.

Create one, then point a number at it:
  hail agents create "Front desk" --prompt-file ./front-desk.md --first-message "How can I help?"
  hail numbers route <number-id> --calls <agent-id> --texts <agent-id>`,
	}
	cmd.AddCommand(newAgentsListCmd(opts))
	cmd.AddCommand(newAgentsGetCmd(opts))
	cmd.AddCommand(newAgentsCreateCmd(opts))
	cmd.AddCommand(newAgentsUpdateCmd(opts))
	cmd.AddCommand(newAgentsDeleteCmd(opts))
	cmd.AddCommand(newAgentsRotateToolSecretCmd(opts))
	return cmd
}

// --------------------------------------------------------------------------- //
// list / get
// --------------------------------------------------------------------------- //

func newAgentsListCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:     "list",
		Aliases: []string{"ls"},
		Short:   "List the org's agents",
		Args:    cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			resp, err := apiClient.ListAgentsV1AgentsGetWithResponse(cmd.Context(), &client.ListAgentsV1AgentsGetParams{})
			if err != nil {
				return fmt.Errorf("agents API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			return printAgentList(opts, resp.JSON200)
		},
	}
}

func newAgentsGetCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:   "get <id>",
		Short: "Show one agent",
		Args:  argsOrHelp(1, "<id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			id, err := uuid.Parse(args[0])
			if err != nil {
				return fmt.Errorf("agent id must be a UUID: %w", err)
			}
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			resp, err := apiClient.GetAgentV1AgentsAgentIdGetWithResponse(
				cmd.Context(), openapi_types.UUID(id), &client.GetAgentV1AgentsAgentIdGetParams{})
			if err != nil {
				return fmt.Errorf("agents API: %w", err)
			}
			if resp.HTTPResponse.StatusCode == http.StatusNotFound {
				return fmt.Errorf("agent %s not found (or not in your org)", id)
			}
			if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			return printAgent(opts, resp.JSON200, false)
		},
	}
}

// --------------------------------------------------------------------------- //
// create / update
// --------------------------------------------------------------------------- //

// agentFlags are shared by create and update. update sends only the flags
// the user set (cobra's Changed), so a field left out keeps its value.
type agentFlags struct {
	prompt          string
	promptFile      string
	firstMessage    string
	aiLine          string
	noAILine        bool
	voiceID         string
	language        string
	maxMinutes      int
	handoverMinutes int
	tools           []string
	noSms           bool
	noEmail         bool
	noCalls         bool
	status          string
	name            string
	handover        []string
	summaryTo       []string
	httpToolsFile   string
	knowledge       bool
	leaveVoicemail  bool
	followLanguage  bool
}

func (f *agentFlags) bind(cmd *cobra.Command) {
	cmd.Flags().StringVar(&f.prompt, "prompt", "", "Task instructions (system prompt)")
	cmd.Flags().StringVar(&f.promptFile, "prompt-file", "", "Read the instructions from a file ('-' for stdin)")
	cmd.Flags().StringVar(&f.firstMessage, "first-message", "", "Opening line, after the AI line; on calls it answers with the built-in AI line, a short form of it goes after the first sentence, or first when the greeting is one question ('' = none: waits on calls it answers, usually writes an opening on calls it places)")
	cmd.Flags().StringVar(&f.aiLine, "ai-line", "", "AI line template; {org} becomes the organization name ('' = workspace line)")
	cmd.Flags().BoolVar(&f.noAILine, "no-ai-line", false, "Do not speak the AI line (you verified it is not required)")
	cmd.Flags().StringVar(&f.voiceID, "voice", "", "TTS voice id")
	cmd.Flags().StringVar(&f.language, "language", "", "Spoken language, ISO 639-1 (e.g. fr)")
	cmd.Flags().IntVar(&f.maxMinutes, "max-minutes", 0, "Soft cap per call, 1..60 minutes (0 = workspace limit)")
	cmd.Flags().IntVar(&f.handoverMinutes, "handover-max-minutes", 0, "Call limit after a handover contact answers, 1..60 minutes (0 = default, 30)")
	cmd.Flags().StringSliceVar(&f.tools, "tools", nil, "Allowed tools, comma-separated ('' = none but the tools every call keeps; HTTP and integration tools stay on with any list; omitted = all; on update, --all-tools resets to all)")
	cmd.Flags().BoolVar(&f.noSms, "no-sms", false, "Do not answer texts")
	cmd.Flags().BoolVar(&f.noEmail, "no-email", false, "Do not answer email")
	cmd.Flags().BoolVar(&f.noCalls, "no-calls", false, "Do not answer calls")
	cmd.Flags().StringVar(&f.status, "status", "", "live or paused")
	cmd.Flags().StringArrayVar(&f.handover, "handover", nil, "Person the agent may hand a live call to: <contact_id>=<note>, where contact_id is a contact id or member:<user id> (repeatable; replaces the list)")
	cmd.Flags().StringArrayVar(&f.summaryTo, "summary-to", nil, "Person emailed a summary after each call: a contact id (with an email address) or member:<user id> (repeatable; replaces the list). Off by default. You can also get call results with the call.summarized webhook, or have the agent add notes to your CRM or help desk")
	cmd.Flags().BoolVar(&f.followLanguage, "follow-caller-language", false, "Answer in the caller's language when they switch to another one the call can hear and speak, see hail.so/docs/languages (off by default: a call changes language when the person asks); --follow-caller-language=false turns it off")
	cmd.Flags().BoolVar(&f.knowledge, "knowledge", true, "Answer from the workspace's knowledge base (hail knowledge) once it has a document; --knowledge=false turns it off")
	cmd.Flags().BoolVar(&f.leaveVoicemail, "leave-voicemail", true, "Leave a short message when a call the agent places reaches voicemail (on by default); --leave-voicemail=false hangs up without one")
	cmd.Flags().StringVar(&f.httpToolsFile, "http-tools-file", "", "JSON file with a list of HTTP tools the agent may call (replaces the list). For an API not written for Hail, set \"body_mode\": \"arguments\". See docs/public/agents.md")
}

// readHTTPTools reads --http-tools-file: a JSON array of tool objects, sent
// as is. The API checks each field.
func (f *agentFlags) readHTTPTools() ([]any, error) {
	data, err := os.ReadFile(f.httpToolsFile)
	if err != nil {
		return nil, fmt.Errorf("read --http-tools-file: %w", err)
	}
	var tools []any
	if err := json.Unmarshal(data, &tools); err != nil {
		return nil, fmt.Errorf("--http-tools-file must hold a JSON array of tools: %w", err)
	}
	if tools == nil {
		// `null` would read as "leave the list"; [] clears it.
		return nil, fmt.Errorf("--http-tools-file must hold a JSON array of tools, got null (use [] for no tools)")
	}
	return tools, nil
}

func (f *agentFlags) readPrompt() (string, bool, error) {
	if f.promptFile != "" {
		var data []byte
		var err error
		if f.promptFile == "-" {
			data, err = readAllStdin()
		} else {
			data, err = os.ReadFile(f.promptFile)
		}
		if err != nil {
			return "", false, fmt.Errorf("read --prompt-file: %w", err)
		}
		return strings.TrimSpace(string(data)), true, nil
	}
	if f.prompt != "" {
		return f.prompt, true, nil
	}
	return "", false, nil
}

func readAllStdin() ([]byte, error) {
	var buf bytes.Buffer
	_, err := buf.ReadFrom(os.Stdin)
	return buf.Bytes(), err
}

// body returns the JSON object for create (all set fields) or update (only
// flags the user changed). Built as a map so update can send explicit nulls.
//
// The API replaces voice_config as a whole, so on update the voice argument is the
// agent's current voice_config: --voice or --language alone must not drop the
// other setting (or the TTS provider and the rest of the stored config).
func (f *agentFlags) body(cmd *cobra.Command, create bool, voice map[string]any) (map[string]any, error) {
	// Both verbs send only what the user asked for: the API's defaults apply
	// on create, and untouched fields keep their value on update.
	b := map[string]any{}
	changed := func(name string) bool { return cmd.Flags().Changed(name) }

	prompt, has, err := f.readPrompt()
	if err != nil {
		return nil, err
	}
	if has {
		b["system_prompt"] = prompt
	} else if create {
		return nil, fmt.Errorf("--prompt or --prompt-file is required")
	}
	if f.name != "" {
		b["name"] = f.name
	}
	if changed("first-message") {
		b["first_message"] = nullIfEmpty(f.firstMessage)
	}
	if changed("ai-line") {
		b["ai_disclosure_line"] = nullIfEmpty(f.aiLine)
	}
	if changed("no-ai-line") {
		b["ai_disclosure"] = !f.noAILine
	}
	if changed("no-sms") {
		b["sms_enabled"] = !f.noSms
	}
	if changed("no-email") {
		b["email_enabled"] = !f.noEmail
	}
	if changed("no-calls") {
		b["voice_enabled"] = !f.noCalls
	}
	if changed("knowledge") {
		b["knowledge"] = f.knowledge
	}
	if changed("leave-voicemail") {
		b["leave_voicemail"] = f.leaveVoicemail
	}
	if changed("follow-caller-language") {
		b["follow_caller_language"] = f.followLanguage
	}
	if changed("status") && f.status != "" {
		b["status"] = f.status
	}
	if changed("max-minutes") {
		if f.maxMinutes == 0 {
			b["max_duration_seconds"] = nil
		} else {
			b["max_duration_seconds"] = f.maxMinutes * 60
		}
	}
	if changed("handover-max-minutes") {
		if f.handoverMinutes == 0 {
			b["handover_max_duration_seconds"] = nil
		} else {
			b["handover_max_duration_seconds"] = f.handoverMinutes * 60
		}
	}
	if changed("tools") {
		// pflag hands `--tools ''` over as an empty, non-nil slice: only the
		// tools every call keeps.
		b["tools"] = f.tools
	}
	if changed("handover") {
		contacts := []map[string]string{}
		for _, h := range f.handover {
			id, note, ok := strings.Cut(h, "=")
			// A contact id or member:<user id>, as `hail contacts list` shows.
			if _, err := uuid.Parse(strings.TrimPrefix(id, "member:")); err != nil || !ok || strings.TrimSpace(note) == "" {
				return nil, fmt.Errorf("--handover must be <contact_id>=<note>, got %q", h)
			}
			if utf8.RuneCountInString(note) > 200 {
				return nil, fmt.Errorf("--handover note for %s is longer than 200 characters", id)
			}
			contacts = append(contacts, map[string]string{"contact_id": id, "note": strings.TrimSpace(note)})
		}
		b["handover_contacts"] = contacts
	}
	if changed("summary-to") {
		ids := []string{}
		for _, id := range f.summaryTo {
			if _, err := uuid.Parse(strings.TrimPrefix(id, "member:")); err != nil {
				return nil, fmt.Errorf("--summary-to must be a contact id or member:<user id>, got %q", id)
			}
			ids = append(ids, id)
		}
		b["call_summary_to"] = ids
	}
	if changed("http-tools-file") {
		tools, err := f.readHTTPTools()
		if err != nil {
			return nil, err
		}
		b["http_tools"] = tools
	}
	if changed("voice") || changed("language") {
		vc := map[string]any{}
		for k, v := range voice {
			vc[k] = v
		}
		setOrClear := func(key, value string) {
			if value == "" {
				delete(vc, key)
			} else {
				vc[key] = value
			}
		}
		if changed("voice") {
			setOrClear("voice_id", f.voiceID)
		}
		if changed("language") {
			setOrClear("language", f.language)
		}
		b["voice_config"] = vc
	}
	return b, nil
}

// currentVoiceConfig is the agent's stored voice_config, the base an update
// of --voice or --language is merged into.
func currentVoiceConfig(ctx context.Context, apiClient *client.ClientWithResponses, id uuid.UUID) (map[string]any, error) {
	resp, err := apiClient.GetAgentV1AgentsAgentIdGetWithResponse(
		ctx, openapi_types.UUID(id), &client.GetAgentV1AgentsAgentIdGetParams{})
	if err != nil {
		return nil, fmt.Errorf("agents API: %w", err)
	}
	if resp.HTTPResponse.StatusCode == http.StatusNotFound {
		return nil, fmt.Errorf("agent %s not found (or not in your org)", id)
	}
	if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
		return nil, apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	return resp.JSON200.VoiceConfig, nil
}

func nullIfEmpty(s string) any {
	if s == "" {
		return nil
	}
	return s
}

func newAgentsCreateCmd(opts *Options) *cobra.Command {
	f := &agentFlags{}
	cmd := &cobra.Command{
		Use:   "create <name>",
		Short: "Create an agent",
		Long: `hail agents create — save an agent.

Example:
  hail agents create "Front desk" --prompt-file ./front-desk.md \
    --first-message "Thanks for calling. How can I help?" --language en`,
		Args: argsOrHelp(1, "<name>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			f.name = args[0]
			body, err := f.body(cmd, true, nil)
			if err != nil {
				return err
			}
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			raw, _ := json.Marshal(body)
			resp, err := apiClient.CreateAgentV1AgentsPostWithBodyWithResponse(
				cmd.Context(), &client.CreateAgentV1AgentsPostParams{}, "application/json", bytes.NewReader(raw))
			if err != nil {
				return fmt.Errorf("agents API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusCreated || resp.JSON201 == nil {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			return printAgent(opts, resp.JSON201, true)
		},
	}
	f.bind(cmd)
	return cmd
}

func newAgentsUpdateCmd(opts *Options) *cobra.Command {
	f := &agentFlags{}
	var allTools, noHandover, noSummary, noHTTPTools bool
	cmd := &cobra.Command{
		Use:   "update <id>",
		Short: "Change an agent (only the flags you pass change)",
		Args:  argsOrHelp(1, "<id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			id, err := uuid.Parse(args[0])
			if err != nil {
				return fmt.Errorf("agent id must be a UUID: %w", err)
			}
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			var voice map[string]any
			if cmd.Flags().Changed("voice") || cmd.Flags().Changed("language") {
				if voice, err = currentVoiceConfig(cmd.Context(), apiClient, id); err != nil {
					return err
				}
			}
			body, err := f.body(cmd, false, voice)
			if err != nil {
				return err
			}
			if allTools {
				body["tools"] = nil // null: every tool the channels support
			}
			if noHandover {
				body["handover_contacts"] = []map[string]string{} // []: clear the list
			}
			if noSummary {
				body["call_summary_to"] = []string{} // []: stop the summary emails
			}
			if noHTTPTools {
				body["http_tools"] = []any{} // []: remove every HTTP tool
			}
			if len(body) == 0 {
				return fmt.Errorf("nothing to change: pass at least one flag")
			}
			raw, _ := json.Marshal(body)
			resp, err := apiClient.UpdateAgentV1AgentsAgentIdPatchWithBodyWithResponse(
				cmd.Context(), openapi_types.UUID(id), &client.UpdateAgentV1AgentsAgentIdPatchParams{},
				"application/json", bytes.NewReader(raw))
			if err != nil {
				return fmt.Errorf("agents API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			return printAgent(opts, resp.JSON200, true)
		},
	}
	f.bind(cmd)
	cmd.Flags().StringVar(&f.name, "name", "", "New display name")
	cmd.Flags().BoolVar(&allTools, "all-tools", false, "Allow every tool again (clears --tools)")
	cmd.Flags().BoolVar(&noHandover, "no-handover", false, "Remove all handover contacts")
	cmd.MarkFlagsMutuallyExclusive("tools", "all-tools")
	cmd.Flags().BoolVar(&noHTTPTools, "no-http-tools", false, "Remove all HTTP tools")
	cmd.MarkFlagsMutuallyExclusive("handover", "no-handover")
	cmd.Flags().BoolVar(&noSummary, "no-summary", false, "Stop emailing call summaries")
	cmd.MarkFlagsMutuallyExclusive("summary-to", "no-summary")
	cmd.MarkFlagsMutuallyExclusive("http-tools-file", "no-http-tools")
	return cmd
}

func newAgentsRotateToolSecretCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:   "rotate-tool-secret <id>",
		Short: "Make a new secret for the agent's HTTP tool requests (shown once)",
		Args:  argsOrHelp(1, "<id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			id, err := uuid.Parse(args[0])
			if err != nil {
				return fmt.Errorf("agent id must be a UUID: %w", err)
			}
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			resp, err := apiClient.RotateToolSecretV1AgentsAgentIdRotateToolSecretPostWithResponse(
				cmd.Context(), openapi_types.UUID(id), &client.RotateToolSecretV1AgentsAgentIdRotateToolSecretPostParams{})
			if err != nil {
				return fmt.Errorf("agents API: %w", err)
			}
			if resp.HTTPResponse.StatusCode == http.StatusNotFound {
				return fmt.Errorf("agent %s not found (or not in your org)", id)
			}
			if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			return printAgent(opts, resp.JSON200, true)
		},
	}
}

func newAgentsDeleteCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:   "delete <id>",
		Short: "Delete an agent; its numbers ring out again",
		Args:  argsOrHelp(1, "<id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			id, err := uuid.Parse(args[0])
			if err != nil {
				return fmt.Errorf("agent id must be a UUID: %w", err)
			}
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			resp, err := apiClient.DeleteAgentV1AgentsAgentIdDeleteWithResponse(
				cmd.Context(), openapi_types.UUID(id), &client.DeleteAgentV1AgentsAgentIdDeleteParams{})
			if err != nil {
				return fmt.Errorf("agents API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusNoContent {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			if !opts.JSON {
				fmt.Fprintf(opts.Stdout, "✓ Agent %s deleted\n", id)
			}
			return nil
		},
	}
}

// --------------------------------------------------------------------------- //
// numbers route
// --------------------------------------------------------------------------- //

type numberRouteFlags struct {
	calls string
	texts string
}

// newNumberRouteCmd hangs off `hail numbers`: which agent answers.
func newNumberRouteCmd(opts *Options) *cobra.Command {
	f := &numberRouteFlags{}
	cmd := &cobra.Command{
		Use:   "route <id>",
		Short: "Choose the agent that answers calls and texts on a number",
		Long: `hail numbers route — point a number at an agent.

--calls <agent-id> registers the number for inbound calls at the carrier and
on Hail's LiveKit inbound trunk; --calls none unregisters it (calls ring
out). --texts <agent-id> makes the agent answer texts; --texts none sends
texts to your webhooks only. A flag left out keeps its value. The agent
needs no other change: calls and texts turn on for it as you route them.

--calls works on a number with no call flow, or one where a single agent
answers. On a call flow that rings a phone first, --calls none changes
nothing and the phone keeps ringing: 'hail numbers flow delete <id>' stops
the calls. To change any other call flow, use 'hail numbers flow set'.`,
		Args: argsOrHelp(1, "<id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			if !cmd.Flags().Changed("calls") && !cmd.Flags().Changed("texts") {
				return fmt.Errorf("pass --calls and/or --texts")
			}
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			id, err := resolveNumberID(cmd.Context(), apiClient, args[0])
			if err != nil {
				return err
			}
			body := map[string]any{}
			if cmd.Flags().Changed("calls") {
				body["voice_agent_id"], err = agentRef(f.calls)
				if err != nil {
					return err
				}
			}
			if cmd.Flags().Changed("texts") {
				body["sms_agent_id"], err = agentRef(f.texts)
				if err != nil {
					return err
				}
			}
			return runNumberRoute(cmd.Context(), opts, id, body)
		},
	}
	cmd.Flags().StringVar(&f.calls, "calls", "", "Agent id that answers calls, or 'none'")
	cmd.Flags().StringVar(&f.texts, "texts", "", "Agent id that answers texts, or 'none'")
	return cmd
}

func agentRef(s string) (any, error) {
	if s == "" || strings.EqualFold(s, "none") {
		return nil, nil
	}
	id, err := uuid.Parse(s)
	if err != nil {
		return nil, fmt.Errorf("agent id must be a UUID or 'none': %w", err)
	}
	return id.String(), nil
}

func runNumberRoute(ctx context.Context, opts *Options, id uuid.UUID, body map[string]any) error {
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	raw, _ := json.Marshal(body)
	resp, err := apiClient.RouteNumberV1NumbersNumberIdPatchWithBodyWithResponse(
		ctx, openapi_types.UUID(id), &client.RouteNumberV1NumbersNumberIdPatchParams{},
		"application/json", bytes.NewReader(raw))
	if err != nil {
		return fmt.Errorf("numbers API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	return printPhoneNumber(opts, resp.JSON200, true)
}

// --------------------------------------------------------------------------- //
// printers
// --------------------------------------------------------------------------- //

func printAgent(opts *Options, a *client.AgentResponse, banner bool) error {
	if opts.JSON {
		return printJSON(opts.Stdout, a)
	}
	if banner {
		fmt.Fprintf(opts.Stdout, "✓ Agent %s: %s\n", a.Name, a.Id.String())
	} else {
		fmt.Fprintf(opts.Stdout, "Agent %s: %s\n", a.Name, a.Id.String())
	}
	fmt.Fprintf(opts.Stdout, "  Status:        %s\n", a.Status)
	fmt.Fprintf(opts.Stdout, "  AI line:       %s\n", describeAILine(a))
	if a.FirstMessage != nil && *a.FirstMessage != "" {
		fmt.Fprintf(opts.Stdout, "  First message: %s\n", *a.FirstMessage)
	} else {
		fmt.Fprintf(opts.Stdout, "  First message: (none: waits on calls it answers, usually writes an opening on calls it places)\n")
	}
	fmt.Fprintf(opts.Stdout, "  Calls:         %s\n", yesNo(a.VoiceEnabled))
	fmt.Fprintf(opts.Stdout, "  Texts:         %s\n", yesNo(a.SmsEnabled))
	fmt.Fprintf(opts.Stdout, "  Email:         %s\n", yesNo(a.EmailEnabled == nil || *a.EmailEnabled))
	if a.EmailInboxes != nil {
		for _, inbox := range *a.EmailInboxes {
			fmt.Fprintf(opts.Stdout, "  Email inbox:   %s\n", inbox.Address)
		}
	}
	if a.NoEmailInboxReason != nil {
		fmt.Fprintf(opts.Stdout, "  Email inbox:   none (%s)\n", *a.NoEmailInboxReason)
	}
	fmt.Fprintf(opts.Stdout, "  Knowledge:     %s\n", yesNo(a.Knowledge != nil && *a.Knowledge))
	fmt.Fprintf(opts.Stdout, "  Voicemail:     %s\n", describeVoicemail(a))
	fmt.Fprintf(opts.Stdout, "  Follow caller: %s\n", yesNo(a.FollowCallerLanguage != nil && *a.FollowCallerLanguage))
	if a.MaxDurationSeconds != nil {
		fmt.Fprintf(opts.Stdout, "  Max length:    %d min\n", *a.MaxDurationSeconds/60)
	}
	if a.Tools != nil {
		fmt.Fprintf(opts.Stdout, "  Tools:         %s\n", strings.Join(*a.Tools, ", "))
	}
	if a.HttpTools != nil && len(*a.HttpTools) > 0 {
		names := make([]string, 0, len(*a.HttpTools))
		for _, t := range *a.HttpTools {
			names = append(names, fmt.Sprintf("%s (%s)", t.Name, t.Method))
		}
		fmt.Fprintf(opts.Stdout, "  HTTP tools:    %s\n", strings.Join(names, ", "))
	}
	if a.HttpToolSecret != nil {
		fmt.Fprintf(opts.Stdout, "  Tool secret:   %s\n", *a.HttpToolSecret)
		fmt.Fprintf(opts.Stdout, "                 (shown once: store it to verify X-Hail-Signature)\n")
	}
	fmt.Fprintf(opts.Stdout, "  Instructions:\n")
	for _, line := range strings.Split(a.SystemPrompt, "\n") {
		fmt.Fprintf(opts.Stdout, "    %s\n", line)
	}
	return nil
}

func describeAILine(a *client.AgentResponse) string {
	if !a.AiDisclosure {
		return "off"
	}
	if a.AiDisclosureLine != nil && *a.AiDisclosureLine != "" {
		return *a.AiDisclosureLine
	}
	return "workspace default"
}

func describeVoicemail(a *client.AgentResponse) string {
	if a.LeaveVoicemail != nil && !*a.LeaveVoicemail {
		return "hang up without a message"
	}
	return "leave a short message"
}

func yesNo(b bool) string {
	if b {
		return "yes"
	}
	return "no"
}

func printAgentList(opts *Options, body *client.AgentListResponse) error {
	if opts.JSON {
		return printJSON(opts.Stdout, body)
	}
	if len(body.Items) == 0 {
		fmt.Fprintln(opts.Stdout, "(no agents)")
		return nil
	}
	w := tabwriter.NewWriter(opts.Stdout, 0, 0, 2, ' ', 0)
	fmt.Fprintln(w, "ID\tNAME\tSTATUS\tTEXTS\tAI LINE")
	for _, a := range body.Items {
		fmt.Fprintf(w, "%s\t%s\t%s\t%s\t%s\n", a.Id.String(), a.Name, a.Status, yesNo(a.SmsEnabled), describeAILine(&a))
	}
	return w.Flush()
}
