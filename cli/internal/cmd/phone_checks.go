package cmd

import (
	"cmp"
	"context"
	"fmt"
	"net/http"
	"strings"
	"text/tabwriter"
	"time"

	"github.com/google/uuid"
	openapi_types "github.com/oapi-codegen/runtime/types"
	"github.com/spf13/cobra"

	"github.com/hail-hq/hail/cli/internal/client"
)

// newPhoneChecksCmd builds the `phone-checks` subtree (/v1/phone-checks).
// A call flow rings a person's phone only after the phone is checked.
func newPhoneChecksCmd(opts *Options) *cobra.Command {
	cmd := &cobra.Command{
		Use:   "phone-checks",
		Short: "Check a phone with a code before calls are forwarded to it",
		Long: `hail phone-checks: check a phone before calls are forwarded to it.

Hail sends a 6-digit code to the phone. Confirm the code, and call flows
and agent handovers may then ring that phone.

Example:
  hail phone-checks start +12025550142 --method sms
  hail phone-checks confirm <check-id> 123456`,
	}
	cmd.AddCommand(newPhoneChecksStartCmd(opts))
	cmd.AddCommand(newPhoneChecksGetCmd(opts))
	cmd.AddCommand(newPhoneChecksConfirmCmd(opts))
	cmd.AddCommand(newPhoneChecksListCmd(opts))
	cmd.AddCommand(newPhoneChecksStopCmd(opts))
	return cmd
}

// --------------------------------------------------------------------------- //
// start
// --------------------------------------------------------------------------- //

type phoneChecksStartFlags struct {
	method   string
	language string
}

func newPhoneChecksStartCmd(opts *Options) *cobra.Command {
	f := &phoneChecksStartFlags{}
	cmd := &cobra.Command{
		Use:   "start <phone>",
		Short: "Send a 6-digit code to a phone",
		Long: `hail phone-checks start: send a 6-digit code to a phone.

<phone> is in E.164 (+12025550142). --method sms texts the code. --method
call places a short call that reads the code twice, for phones that cannot
get texts; --language sets the language of that call (such as en, de, fr).

The code works for 10 minutes. A new code replaces the old one.`,
		Example: `  hail phone-checks start +12025550142 --method sms
  hail phone-checks start +12025550143 --method call --language de`,
		Args:    argsOrHelp(1, "<phone>"),
		PreRunE: requireMarkedFlags,
		RunE: func(cmd *cobra.Command, args []string) error {
			if !client.PhoneCheckCreateMethod(f.method).Valid() {
				return helpAndFail(cmd, "--method must be sms or call")
			}
			return runPhoneChecksStart(cmd.Context(), opts, f, args[0])
		},
	}
	cmd.Flags().StringVar(&f.method, "method", "", "How the code arrives: sms or call")
	cmd.Flags().StringVar(&f.language, "language", "", "Language of the code call (such as en, de, fr)")
	cmd.MarkFlagRequired("method")
	return cmd
}

func runPhoneChecksStart(ctx context.Context, opts *Options, f *phoneChecksStartFlags, phone string) error {
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	body := client.PhoneCheckCreate{
		PhoneE164: phone,
		Method:    client.PhoneCheckCreateMethod(f.method),
	}
	if f.language != "" {
		lang := client.PhoneCheckCreateLanguage(f.language)
		body.Language = &lang
	}
	resp, err := apiClient.StartPhoneCheckV1PhoneChecksPostWithResponse(ctx, &client.StartPhoneCheckV1PhoneChecksPostParams{}, body)
	if err != nil {
		return fmt.Errorf("phone checks API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusCreated || resp.JSON201 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	return printPhoneCheck(opts, resp.JSON201, "Code sent", true)
}

// --------------------------------------------------------------------------- //
// get
// --------------------------------------------------------------------------- //

func newPhoneChecksGetCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:   "get <check-id>",
		Short: "Show one phone check",
		Long: `hail phone-checks get: show one phone check, how its last code call ended,
and how a new code can reach the phone.`,
		Example: `  hail phone-checks get <check-id>`,
		Args:    argsOrHelp(1, "<check-id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			id, err := resolvePhoneCheckID(cmd.Context(), apiClient, args[0])
			if err != nil {
				return err
			}
			return runPhoneChecksGet(cmd.Context(), opts, apiClient, id)
		},
	}
}

func runPhoneChecksGet(ctx context.Context, opts *Options, apiClient *client.ClientWithResponses, id uuid.UUID) error {
	resp, err := apiClient.ReadPhoneCheckV1PhoneChecksCheckIdGetWithResponse(
		ctx, openapi_types.UUID(id), &client.ReadPhoneCheckV1PhoneChecksCheckIdGetParams{})
	if err != nil {
		return fmt.Errorf("phone checks API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	return printPhoneCheck(opts, resp.JSON200, "Phone check", false)
}

// --------------------------------------------------------------------------- //
// confirm
// --------------------------------------------------------------------------- //

func newPhoneChecksConfirmCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:   "confirm <check-id> <code>",
		Short: "Confirm a phone with the code it received",
		Long: `hail phone-checks confirm: confirm a phone with the 6-digit code it received.

<check-id> is the id 'hail phone-checks start' printed (full UUID or 4+ char
prefix). Once confirmed, call flows and agent handovers may ring the phone.`,
		Example: `  hail phone-checks confirm <check-id> 123456`,
		Args:    argsOrHelp(2, "<check-id> <code>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			id, err := resolvePhoneCheckID(cmd.Context(), apiClient, args[0])
			if err != nil {
				return err
			}
			return runPhoneChecksConfirm(cmd.Context(), opts, apiClient, id, args[1])
		},
	}
}

func runPhoneChecksConfirm(ctx context.Context, opts *Options, apiClient *client.ClientWithResponses, id uuid.UUID, code string) error {
	resp, err := apiClient.ConfirmPhoneCheckV1PhoneChecksCheckIdConfirmPostWithResponse(
		ctx, openapi_types.UUID(id), &client.ConfirmPhoneCheckV1PhoneChecksCheckIdConfirmPostParams{},
		client.PhoneCheckConfirm{Code: code})
	if err != nil {
		return fmt.Errorf("phone checks API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	return printPhoneCheck(opts, resp.JSON200, "Phone checked", false)
}

// --------------------------------------------------------------------------- //
// list
// --------------------------------------------------------------------------- //

type phoneChecksListFlags struct {
	limit  int
	cursor string
	all    bool
}

func newPhoneChecksListCmd(opts *Options) *cobra.Command {
	f := &phoneChecksListFlags{}
	cmd := &cobra.Command{
		Use:     "list",
		Aliases: []string{"ls"},
		Short:   "List the workspace's phone checks, newest first",
		Args:    cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			return runPhoneChecksList(cmd.Context(), opts, f)
		},
	}
	cmd.Flags().IntVar(&f.limit, "limit", 50, "Page size (1..200)")
	cmd.Flags().StringVar(&f.cursor, "cursor", "", "Resume from a previous next_cursor")
	cmd.Flags().BoolVar(&f.all, "all", false, "Walk every page")
	return cmd
}

func runPhoneChecksList(ctx context.Context, opts *Options, f *phoneChecksListFlags) error {
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	items, next, err := walkCursor(f.all, f.cursor, opts.Stderr, "phone checks",
		func(cursor string) (cursorPage[client.PhoneCheckResponse], error) {
			params := &client.ListPhoneChecksV1PhoneChecksGetParams{
				Cursor: strPtr(cursor),
				Limit:  &f.limit,
			}
			resp, err := apiClient.ListPhoneChecksV1PhoneChecksGetWithResponse(ctx, params)
			if err != nil {
				return cursorPage[client.PhoneCheckResponse]{}, fmt.Errorf("phone checks API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
				return cursorPage[client.PhoneCheckResponse]{}, apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			return cursorPage[client.PhoneCheckResponse]{items: resp.JSON200.Items, nextCursor: resp.JSON200.NextCursor}, nil
		})
	if err != nil {
		return err
	}
	return printPhoneCheckList(opts, &client.PhoneCheckListResponse{Items: items, NextCursor: next})
}

// --------------------------------------------------------------------------- //
// stop
// --------------------------------------------------------------------------- //

// newPhoneChecksStopCmd stops at once, with no --yes flag, like the CLI's
// delete commands. A new code confirmed later undoes it.
func newPhoneChecksStopCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:   "stop <check-id>",
		Short: "Stop call flows from ringing a phone",
		Long: `hail phone-checks stop: call flows stop ringing the phone until a new
code is confirmed. Any open code ends.

A number whose call flow cannot answer without this phone stops taking
calls. To use the phone again, run 'hail phone-checks start' and confirm
the new code.`,
		Example: `  hail phone-checks stop <check-id>`,
		Args:    argsOrHelp(1, "<check-id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			id, err := resolvePhoneCheckID(cmd.Context(), apiClient, args[0])
			if err != nil {
				return err
			}
			return runPhoneChecksStop(cmd.Context(), opts, apiClient, id)
		},
	}
}

func runPhoneChecksStop(ctx context.Context, opts *Options, apiClient *client.ClientWithResponses, id uuid.UUID) error {
	resp, err := apiClient.StopPhoneCheckV1PhoneChecksCheckIdDeleteWithResponse(
		ctx, openapi_types.UUID(id), &client.StopPhoneCheckV1PhoneChecksCheckIdDeleteParams{})
	if err != nil {
		return fmt.Errorf("phone checks API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	return printPhoneCheck(opts, resp.JSON200, "Phone stopped", false)
}

// --------------------------------------------------------------------------- //
// printers
// --------------------------------------------------------------------------- //

// printPhoneCheck prints the confirm command after every start: a phone
// already verified gets a new code too, and stays verified until it is
// confirmed. The note about a code still on its way is for start only:
// last_send keeps its value after a confirm or a stop.
func printPhoneCheck(opts *Options, c *client.PhoneCheckResponse, verb string, confirmHint bool) error {
	if opts.JSON {
		return printJSON(opts.Stdout, c)
	}
	fmt.Fprintf(opts.Stdout, "✓ %s: %s\n", verb, c.Id.String())
	fmt.Fprintf(opts.Stdout, "  Phone:  %s\n", c.PhoneE164)
	fmt.Fprintf(opts.Stdout, "  Method: %s\n", string(c.Method))
	fmt.Fprintf(opts.Stdout, "  Status: %s\n", string(c.Status))
	if c.LastCall != nil {
		fmt.Fprintf(opts.Stdout, "  Call:   %s\n", strings.ReplaceAll(string(*c.LastCall), "_", " "))
	}
	if c.Methods != nil {
		ways := make([]string, len(*c.Methods))
		for i, m := range *c.Methods {
			ways[i] = string(m)
		}
		fmt.Fprintf(opts.Stdout, "  Codes:  %s\n", cmp.Or(strings.Join(ways, ", "), "cannot reach this phone"))
	}
	if confirmHint && c.LastSend != nil && *c.LastSend == client.PhoneCheckResponseLastSendUnconfirmed {
		fmt.Fprintln(opts.Stdout, "  The code may still arrive. If none comes, run start again for a new code.")
	}
	if confirmHint {
		fmt.Fprintf(opts.Stdout, "  Next:   hail phone-checks confirm %s <code>\n", c.Id.String())
	}
	return nil
}

func printPhoneCheckList(opts *Options, body *client.PhoneCheckListResponse) error {
	if opts.JSON {
		return printJSON(opts.Stdout, body)
	}
	if len(body.Items) == 0 {
		fmt.Fprintln(opts.Stdout, "(no phone checks)")
		return nil
	}
	w := tabwriter.NewWriter(opts.Stdout, 0, 0, 2, ' ', 0)
	fmt.Fprintln(w, "ID\tPHONE\tSTATUS\tMETHOD\tVERIFIED")
	for _, c := range body.Items {
		verified := ""
		if c.VerifiedAt != nil {
			verified = c.VerifiedAt.Format(time.RFC3339)
		}
		fmt.Fprintf(w, "%s\t%s\t%s\t%s\t%s\n", c.Id, c.PhoneE164, string(c.Status), string(c.Method), verified)
	}
	if err := w.Flush(); err != nil {
		return fmt.Errorf("write table: %w", err)
	}
	if body.NextCursor != nil && *body.NextCursor != "" {
		fmt.Fprintf(opts.Stdout, "\nmore: --cursor %s\n", strings.TrimSpace(*body.NextCursor))
	}
	return nil
}
