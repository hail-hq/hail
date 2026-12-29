package cmd

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"

	"github.com/google/uuid"
	openapi_types "github.com/oapi-codegen/runtime/types"
	"github.com/spf13/cobra"

	"github.com/hail-hq/hail/cli/internal/client"
)

// newNumberFlowCmd hangs off `hail numbers`: what happens when someone
// calls the number (GET/PUT/DELETE /v1/numbers/{id}/call-flow).
func newNumberFlowCmd(opts *Options) *cobra.Command {
	cmd := &cobra.Command{
		Use:   "flow",
		Short: "Show, save or delete what happens when someone calls a number",
		Long: `hail numbers flow: the call flow of a number.

A call flow is a set of steps and the arrows between them. A call enters at
the start step. An agent step hands the call to a voice agent. A ring step
rings phones. An end step hangs up.

<id> is the number's id (full UUID or 4+ char prefix), as 'hail numbers list' shows it.`,
	}
	cmd.AddCommand(newNumberFlowGetCmd(opts))
	cmd.AddCommand(newNumberFlowSetCmd(opts))
	cmd.AddCommand(newNumberFlowDeleteCmd(opts))
	return cmd
}

// --------------------------------------------------------------------------- //
// get
// --------------------------------------------------------------------------- //

func newNumberFlowGetCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:   "get <id>",
		Short: "Show the call flow of a number",
		Long: `hail numbers flow get: show the call flow of a number.

To change it, save it as a file, edit the file, and send it back:
  hail numbers flow get <number-id> --json > flow.json
  hail numbers flow set <number-id> --file flow.json`,
		Args: argsOrHelp(1, "<id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			id, err := resolveNumberID(cmd.Context(), apiClient, args[0])
			if err != nil {
				return err
			}
			return runNumberFlowGet(cmd.Context(), opts, apiClient, id)
		},
	}
}

func runNumberFlowGet(ctx context.Context, opts *Options, apiClient *client.ClientWithResponses, id uuid.UUID) error {
	resp, err := apiClient.GetCallFlowV1NumbersNumberIdCallFlowGetWithResponse(
		ctx, openapi_types.UUID(id), &client.GetCallFlowV1NumbersNumberIdCallFlowGetParams{})
	if err != nil {
		return fmt.Errorf("numbers API: %w", err)
	}
	if resp.HTTPResponse.StatusCode == http.StatusNotFound {
		// 404 means no such number or no flow yet: the API's text says which.
		if detail := apiDetail(resp.Body); detail != "" {
			return errors.New(detail)
		}
	}
	if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	return printFlow(opts, resp.JSON200, resp.Body, false)
}

// --------------------------------------------------------------------------- //
// set
// --------------------------------------------------------------------------- //

type numberFlowSetFlags struct {
	file string
}

func newNumberFlowSetCmd(opts *Options) *cobra.Command {
	f := &numberFlowSetFlags{}
	cmd := &cobra.Command{
		Use:   "set <id>",
		Short: "Save the whole call flow of a number from a JSON file",
		Long: `hail numbers flow set: replace the whole call flow of a number.

--file is a JSON file in the shape of PUT /v1/numbers/{number_id}/call-flow
(FlowIn in openapi/openapi.yaml), or - to read it from stdin. The file of
'hail numbers flow get --json' works as is.

Keep "version" as you last read it. Leave it out only for the number's
first flow. If the flow changed since you read it, Hail refuses the save.

A ring step rings contacts ('hail contacts list' shows their ids). Check
each person's phone with 'hail phone-checks start'. Hail skips a person
whose phone is not confirmed and keeps the rest of the flow; "skipped_targets"
in 'hail numbers flow get --json' lists them.

Example "AI first, then my phone" (an agent that can hand the call to Sam Lee):
  {
    "nodes": [
      {"key": "start", "kind": "start"},
      {"key": "agent", "kind": "agent", "agent_id": "<agent-id>"},
      {"key": "ring", "kind": "ring", "targets": ["<contact-id>"], "ring_seconds": 25}
    ],
    "edges": [
      {"from_key": "start", "to_key": "agent", "kind": "next"},
      {"from_key": "agent", "to_key": "ring", "kind": "handover"}
    ]
  }

Other starting flows:
  AI agent answers   start -> agent (next)
  Ring my phone      start -> ring (next), ring -> end (no_answer)
  My phone, then AI  start -> ring (next), ring -> agent (no_answer),
                     ring -> agent (failed: the phone is busy)`,
		Example: `  hail numbers flow set <number-id> --file flow.json
  cat flow.json | hail numbers flow set <number-id> --file -`,
		Args:    argsOrHelp(1, "<id>"),
		PreRunE: requireMarkedFlags,
		RunE: func(cmd *cobra.Command, args []string) error {
			body, err := readFlowFile(cmd, "--file", f.file)
			if err != nil {
				return err
			}
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			id, err := resolveNumberID(cmd.Context(), apiClient, args[0])
			if err != nil {
				return err
			}
			return runNumberFlowSet(cmd.Context(), opts, apiClient, id, args[0], body)
		},
	}
	cmd.Flags().StringVar(&f.file, "file", "", "JSON file with the whole flow, or - for stdin")
	cmd.MarkFlagRequired("file")
	return cmd
}

// --------------------------------------------------------------------------- //
// delete
// --------------------------------------------------------------------------- //

// newNumberFlowDeleteCmd deletes at once, with no --yes flag, like the
// CLI's other delete commands (`contacts delete`, `agents delete`).
func newNumberFlowDeleteCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:     "delete <id>",
		Aliases: []string{"rm"},
		Short:   "Delete the call flow of a number",
		Long: `hail numbers flow delete: delete the call flow of a number.

The number stops taking calls until it gets an agent
('hail numbers route <id> --calls <agent-id>') or a new flow
('hail numbers flow set <id> --file flow.json').`,
		Args: argsOrHelp(1, "<id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			id, err := resolveNumberID(cmd.Context(), apiClient, args[0])
			if err != nil {
				return err
			}
			return runNumberFlowDelete(cmd.Context(), opts, apiClient, id)
		},
	}
}

func runNumberFlowDelete(ctx context.Context, opts *Options, apiClient *client.ClientWithResponses, id uuid.UUID) error {
	resp, err := apiClient.DeleteCallFlowV1NumbersNumberIdCallFlowDeleteWithResponse(
		ctx, openapi_types.UUID(id), &client.DeleteCallFlowV1NumbersNumberIdCallFlowDeleteParams{})
	if err != nil {
		return fmt.Errorf("numbers API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusNoContent {
		if detail := apiDetail(resp.Body); detail != "" {
			return errors.New(detail)
		}
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	if !opts.JSON {
		fmt.Fprintf(opts.Stdout, "✓ Call flow deleted for number %s\n", id)
		fmt.Fprintln(opts.Stdout, "  The number takes no calls until it gets an agent or a new flow.")
	}
	return nil
}

// readFlowFile reads the file of flag and checks it holds one JSON object. The bytes go
// to the API as they are: the API checks every field and names any unknown
// one, and it drops the read-only fields a `flow get --json` file carries.
func readFlowFile(cmd *cobra.Command, flag, path string) ([]byte, error) {
	var data []byte
	var err error
	if path == "-" {
		data, err = io.ReadAll(cmd.InOrStdin())
	} else {
		data, err = os.ReadFile(path)
	}
	if err != nil {
		return nil, fmt.Errorf("read %s: %w", flag, err)
	}
	var obj map[string]any
	if err := json.Unmarshal(data, &obj); err != nil || obj == nil {
		return nil, fmt.Errorf("%s must hold one JSON object with nodes and edges", flag)
	}
	return data, nil
}

func runNumberFlowSet(ctx context.Context, opts *Options, apiClient *client.ClientWithResponses, id uuid.UUID, number string, body []byte) error {
	resp, err := apiClient.PutCallFlowV1NumbersNumberIdCallFlowPutWithBodyWithResponse(
		ctx, openapi_types.UUID(id), &client.PutCallFlowV1NumbersNumberIdCallFlowPutParams{},
		"application/json", bytes.NewReader(body))
	if err != nil {
		return fmt.Errorf("numbers API: %w", err)
	}
	switch resp.HTTPResponse.StatusCode {
	case http.StatusOK:
		if resp.JSON200 != nil {
			return printFlow(opts, resp.JSON200, resp.Body, true)
		}
	case http.StatusConflict:
		// The API's text first, then the commands: "version" is stale, or
		// missing while a flow exists, or set while none exists.
		detail := apiDetail(resp.Body)
		if detail == "" {
			detail = "The call flow changed since you read it."
		}
		// A free file name: reading into the file just sent would erase the edit.
		latest := unusedFlowFile()
		return fmt.Errorf("%s\nRead it again into a new file, make your change there, and save:\n"+
			"  hail numbers flow get %s --json > %s\n"+
			"  hail numbers flow set %s --file %s\n"+
			"If the number has no call flow yet, leave \"version\" out of the file.",
			detail, number, latest, number, latest)
	case http.StatusUnprocessableEntity:
		if err := flowRulesError(resp.Body); err != nil {
			return err
		}
	}
	return apiError(resp.HTTPResponse.StatusCode, resp.Body)
}

// unusedFlowFile names a file that does not exist in the current folder, so
// a second conflict does not point at the file the first one made.
func unusedFlowFile() string {
	name := "flow-latest.json"
	for n := 2; ; n++ {
		if _, err := os.Lstat(name); err != nil {
			return name
		}
		name = fmt.Sprintf("flow-latest-%d.json", n)
	}
}

// flowRulesError lists every broken rule of a 422 with where it is: the
// step key (and its field) for a flow rule, the field path for a shape error. apiError
// prints only the messages, and a flow can break several rules at once.
func flowRulesError(body []byte) error {
	lines := errorLines(body)
	if len(lines) == 0 {
		return nil
	}
	return fmt.Errorf("flow not saved:\n%s", strings.Join(lines, "\n"))
}

// errorLines is one line per error of a 422, with where it is. A flow inside
// another body ("call_flow") reads the same.
func errorLines(body []byte) []string {
	var v struct {
		Detail []struct {
			Loc []any  `json:"loc"`
			Msg string `json:"msg"`
		} `json:"detail"`
	}
	if err := json.Unmarshal(body, &v); err != nil || len(v.Detail) == 0 {
		return nil
	}
	lines := make([]string, 0, len(v.Detail))
	for _, d := range v.Detail {
		loc := d.Loc
		if len(loc) > 0 && loc[0] == "body" {
			loc = loc[1:]
		}
		if len(loc) > 1 && loc[0] == "call_flow" {
			loc = loc[1:]
		}
		var where string
		// A flow rule names the step by its key, then the field when the
		// rule is about one field of that step. A key can hold spaces, so
		// the field gets its own word: "step front desk, field targets".
		if (len(loc) == 2 || len(loc) == 3) && loc[0] == "nodes" {
			if key, ok := loc[1].(string); ok {
				where = "step " + key
				if len(loc) == 3 {
					where += ", field " + fmt.Sprint(loc[2])
				}
			}
		}
		if where == "" && len(loc) > 0 {
			parts := make([]string, 0, len(loc))
			for _, p := range loc {
				parts = append(parts, fmt.Sprint(p))
			}
			where = strings.Join(parts, ".")
		}
		if where == "" {
			lines = append(lines, "  "+d.Msg)
		} else {
			lines = append(lines, "  "+where+": "+d.Msg)
		}
	}
	return lines
}

// apiDetail returns the API's {"detail": "..."} text, or "" when the body
// has none.
func apiDetail(body []byte) string {
	var v struct {
		Detail string `json:"detail"`
	}
	if err := json.Unmarshal(body, &v); err != nil {
		return ""
	}
	return v.Detail
}

// --------------------------------------------------------------------------- //
// printers
// --------------------------------------------------------------------------- //

// printFlow prints the API's own body for --json, not the decoded struct:
// a field this CLI does not know yet stays in the file, so a
// `flow get --json` file sent back with `flow set` keeps it.
func printFlow(opts *Options, fl *client.FlowOut, raw []byte, saved bool) error {
	if opts.JSON {
		return printJSON(opts.Stdout, json.RawMessage(raw))
	}
	if saved {
		fmt.Fprintf(opts.Stdout, "✓ Call flow saved (version %d)\n", fl.Version)
	} else {
		fmt.Fprintf(opts.Stdout, "Call flow (version %d)\n", fl.Version)
	}
	fmt.Fprintf(opts.Stdout, "  Caller number shown: %s\n", yesNo(fl.ShowCallerNumber == nil || *fl.ShowCallerNumber))
	fmt.Fprintf(opts.Stdout, "  Recording:           %s\n", yesNo(fl.RecordingEnabled != nil && *fl.RecordingEnabled))
	if fl.Language != nil {
		fmt.Fprintf(opts.Stdout, "  Language:            %s\n", string(*fl.Language))
	}
	fmt.Fprintln(opts.Stdout, "  Steps:")
	for _, n := range fl.Nodes {
		fmt.Fprintf(opts.Stdout, "    %s (%s)%s\n", n.Key, string(n.Kind), describeFlowNode(n))
	}
	fmt.Fprintln(opts.Stdout, "  Arrows:")
	for _, e := range fl.Edges {
		fmt.Fprintf(opts.Stdout, "    %s -> %s (%s)\n", e.FromKey, e.ToKey, string(e.Kind))
	}
	return nil
}

func describeFlowNode(n client.FlowNodeOut) string {
	var parts []string
	if n.AgentId != nil {
		parts = append(parts, "agent "+n.AgentId.String()+pausedNote(n.AgentPaused))
	}
	if n.Targets != nil && len(*n.Targets) > 0 {
		parts = append(parts, "rings "+strings.Join(*n.Targets, ", "))
	}
	if n.RingSeconds != nil {
		parts = append(parts, fmt.Sprintf("for %ds", *n.RingSeconds))
	}
	if n.NeedsTargets != nil && *n.NeedsTargets {
		parts = append(parts, "no one Hail can ring: add a person or check their phone")
	} else if n.SkippedTargets != nil && len(*n.SkippedTargets) > 0 {
		parts = append(parts, "skips "+strings.Join(*n.SkippedTargets, ", ")+" until their phone is confirmed")
	}
	if len(parts) == 0 {
		return ""
	}
	return ": " + strings.Join(parts, ", ")
}
