package cmd

import (
	"context"
	"fmt"
	"net/http"
	"text/tabwriter"

	"github.com/google/uuid"
	"github.com/spf13/cobra"

	"github.com/hail-hq/hail/cli/internal/client"
)

// smsFlags are the values bound by `hail sms` — kept as a struct so the
// test suite can poke individual fields without leaking cobra wiring.
type smsFlags struct {
	consentFlags
	body           string
	from           string
	idempotencyKey string
}

// newSmsCmd builds the `sms` command tree.
//
// Mirrors `hail call`'s shape: the parent itself takes a phone-number
// positional argument (`hail sms +1...`) and hosts sibling subcommands
// `status` and `list`.
func newSmsCmd(opts *Options) *cobra.Command {
	f := &smsFlags{}

	cmd := &cobra.Command{
		Use:   "sms <to-number>",
		Short: "Send an outbound SMS (or use a subcommand)",
		Long: `hail sms — send an outbound text message.

Without --from: destinations where the sender-ID carrier delivers a dynamic
alphanumeric sender ID unchanged (about 110 countries, one table per carrier
in core/hailhq/core/sender_id_corridors.py)
use your organization's sender ID (or HAIL, the platform default); Australia
(+61) always uses HAIL when that carrier is Twilio; every other destination,
including the US and
Canada, uses your organization's oldest active SMS-capable number that can
text that country (422 when there is none, with the next step). SMS never
uses the shared voice pool.

Trial texts (free, only to your verified trial phone; console: Overview >
Test a text): without --from, Hail uses one when your own number cannot text
that US phone; set --from to the trial number to use one directly.

Example (minimal):
  hail sms +15551234567 --body "Hello!" --recipient-consent`,
		Args:    argsOrHelp(1, "<to-number>"),
		PreRunE: requireMarkedFlags,
		RunE: func(cmd *cobra.Command, args []string) error {
			return runSms(cmd.Context(), cmd, opts, f, args[0])
		},
	}

	cmd.Flags().StringVar(&f.body, "body", "", "Message text (required)")
	cmd.Flags().StringVar(&f.from, "from", "", "Sender number (default: sender ID for UK/DE/AU, else the org's oldest active SMS-capable number that can text that country)")
	cmd.Flags().StringVar(&f.idempotencyKey, "idempotency-key", "", "Defaults to a fresh UUID")
	f.registerConsentFlags(cmd, "text")
	cmd.MarkFlagRequired("body")

	cmd.AddCommand(newSmsStatusCmd(opts))
	cmd.AddCommand(newSmsListCmd(opts))
	cmd.AddCommand(newSmsSuppressionsCmd(opts))
	cmd.AddCommand(newSmsSenderIdCmd(opts))

	return cmd
}

func runSms(ctx context.Context, cmd *cobra.Command, opts *Options, f *smsFlags, toNumber string) error {
	consentObtainedAt, err := f.validateConsent(cmd)
	if err != nil {
		return err
	}

	body := client.SmsCreate{
		To:   toNumber,
		Body: f.body,
		From: strPtr(f.from),
	}
	body.RecipientConsent = f.recipientConsent
	if f.consentSource != "" {
		body.ConsentSource = strPtr(f.consentSource)
	}
	body.ConsentObtainedAt = consentObtainedAt
	if f.messageType != "" {
		mt := client.SmsCreateMessageType(f.messageType)
		body.MessageType = &mt
	}

	apiClient, err := opts.newClientWithIdempotency(f.idempotencyKey)
	if err != nil {
		return err
	}

	resp, err := apiClient.CreateSmsV1SmsPostWithResponse(ctx, &client.CreateSmsV1SmsPostParams{}, body)
	if err != nil {
		return fmt.Errorf("sms API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusCreated || resp.JSON201 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}

	return printSms(opts, resp.JSON201, true)
}

// printSms renders an SmsResponse — JSON when --json, otherwise a short
// human form mirroring `hail call`'s output style. One renderer for both
// the just-sent view (justSent: ✓/✗ banner + track hint) and the `status`
// view (Requested/Sent/Provider fields) so the two can't drift.
func printSms(opts *Options, sms *client.SmsResponse, justSent bool) error {
	if opts.JSON {
		return printJSON(opts.Stdout, sms)
	}

	switch {
	case justSent && sms.Status == client.SmsResponseStatusFailed:
		fmt.Fprintf(opts.Stdout, "✗ SMS rejected: %s\n", sms.Id.String())
	case justSent:
		fmt.Fprintf(opts.Stdout, "✓ SMS sent: %s\n", sms.Id.String())
	default:
		fmt.Fprintf(opts.Stdout, "SMS:     %s\n", sms.Id.String())
	}
	fmt.Fprintf(opts.Stdout, "  From:      %s\n", sms.FromE164)
	fmt.Fprintf(opts.Stdout, "  To:        %s\n", sms.ToE164)
	fmt.Fprintf(opts.Stdout, "  Status:    %s\n", string(sms.Status))
	if !justSent {
		fmt.Fprintf(opts.Stdout, "  Requested: %s\n", sms.RequestedAt.UTC().Format(utcTSLayout))
		if sms.SentAt != nil {
			fmt.Fprintf(opts.Stdout, "  Sent:      %s\n", sms.SentAt.UTC().Format(utcTSLayout))
		}
	}
	if sms.ErrorCode != nil && *sms.ErrorCode != "" {
		fmt.Fprintf(opts.Stdout, "  Error:     %s\n", *sms.ErrorCode)
	}
	if !justSent && sms.ProviderMessageSid != nil && *sms.ProviderMessageSid != "" {
		fmt.Fprintf(opts.Stdout, "  Provider:  %s\n", *sms.ProviderMessageSid)
	}
	if justSent {
		fmt.Fprintf(opts.Stdout, "  Track:     hail sms status %s\n", sms.Id.String())
	}
	return nil
}

func newSmsStatusCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:     "status <id>",
		Aliases: []string{"get"},
		Short:   "Fetch the current state of one SMS",
		Args:    argsOrHelp(1, "<id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			return runSmsStatus(cmd.Context(), opts, args[0])
		},
	}
}

func runSmsStatus(ctx context.Context, opts *Options, idStr string) error {
	id, err := uuid.Parse(idStr)
	if err != nil {
		return fmt.Errorf("invalid sms id %q: %w", idStr, err)
	}

	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}

	resp, err := apiClient.GetSmsV1SmsSmsIdGetWithResponse(ctx, id, &client.GetSmsV1SmsSmsIdGetParams{})
	if err != nil {
		return fmt.Errorf("sms API: %w", err)
	}
	if resp.HTTPResponse.StatusCode == http.StatusNotFound {
		return fmt.Errorf("sms %s not found (or not in your org)", id.String())
	}
	if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}

	return printSms(opts, resp.JSON200, false)
}

type smsListFlags struct {
	limit  int
	status string
	to     string
	cursor string
}

func newSmsListCmd(opts *Options) *cobra.Command {
	f := &smsListFlags{}
	cmd := &cobra.Command{
		Use:     "list",
		Aliases: []string{"ls"},
		Short:   "List recent SMS messages (cursor-paginated)",
		Args:    cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			return runSmsList(cmd.Context(), opts, f)
		},
	}
	cmd.Flags().IntVar(&f.limit, "limit", 50, "Page size (1..200)")
	cmd.Flags().StringVar(&f.status, "status", "", "Filter by status (queued|sent|delivered|failed|undelivered|received)")
	cmd.Flags().StringVar(&f.to, "to", "", "Filter by destination E.164 number")
	cmd.Flags().StringVar(&f.cursor, "cursor", "", "Resume from a previous next_cursor")
	return cmd
}

func runSmsList(ctx context.Context, opts *Options, f *smsListFlags) error {
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}

	params := &client.ListSmsV1SmsGetParams{
		Limit:  &f.limit,
		Cursor: strPtr(f.cursor),
		To:     strPtr(f.to),
	}
	if f.status != "" {
		s := client.ListSmsV1SmsGetParamsStatus(f.status)
		params.Status = &s
	}

	resp, err := apiClient.ListSmsV1SmsGetWithResponse(ctx, params)
	if err != nil {
		return fmt.Errorf("sms API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}

	return printSmsList(opts, resp.JSON200)
}

// printSmsList prints an SmsListResponse: JSON or a table.
func printSmsList(opts *Options, body *client.SmsListResponse) error {
	if opts.JSON {
		return printJSON(opts.Stdout, body)
	}

	if len(body.Items) == 0 {
		fmt.Fprintln(opts.Stdout, "(no sms)")
		return nil
	}

	tw := tabwriter.NewWriter(opts.Stdout, 0, 0, 2, ' ', 0)
	fmt.Fprintln(tw, "ID\tTO\tSTATUS\tREQUESTED")
	for _, s := range body.Items {
		fmt.Fprintf(tw, "%s\t%s\t%s\t%s\n", s.Id.String(), s.ToE164, string(s.Status), s.RequestedAt.UTC().Format(utcTSLayout))
	}
	if err := tw.Flush(); err != nil {
		return fmt.Errorf("write table: %w", err)
	}
	if body.NextCursor != nil && *body.NextCursor != "" {
		fmt.Fprintf(opts.Stdout, "\nmore: --cursor %s\n", *body.NextCursor)
	}
	return nil
}

// newSmsSuppressionsCmd builds the `sms suppressions` subcommand tree —
// list/delete against the opt-out (STOP/START) suppression list.
func newSmsSuppressionsCmd(opts *Options) *cobra.Command {
	cmd := &cobra.Command{
		Use:   "suppressions",
		Short: "Manage the SMS opt-out (suppression) list",
	}
	cmd.AddCommand(newSmsSuppressionsListCmd(opts))
	cmd.AddCommand(newSmsSuppressionsDeleteCmd(opts))
	return cmd
}

func newSmsSuppressionsListCmd(opts *Options) *cobra.Command {
	var (
		limit  int
		cursor string
	)
	cmd := &cobra.Command{
		Use:   "list",
		Short: "List opted-out numbers (cursor-paginated)",
		Args:  argsOrHelp(0, ""),
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := cmd.Context()
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			resp, err := apiClient.ListSmsSuppressionsV1SmsSuppressionsGetWithResponse(ctx, &client.ListSmsSuppressionsV1SmsSuppressionsGetParams{
				Limit:  &limit,
				Cursor: strPtr(cursor),
			})
			if err != nil {
				return fmt.Errorf("sms suppressions API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			return printSuppressionList(opts, resp.JSON200)
		},
	}
	cmd.Flags().IntVar(&limit, "limit", 50, "Page size (1..200)")
	cmd.Flags().StringVar(&cursor, "cursor", "", "Resume from a previous next_cursor")
	return cmd
}

// printSuppressionList renders one page of suppressions: JSON when --json,
// otherwise one "recipient  reason  source" line per row plus the next
// cursor. Shared by `sms suppressions list` and `email suppressions list`.
func printSuppressionList(opts *Options, page *client.SuppressionListResponse) error {
	if opts.JSON {
		return printJSON(opts.Stdout, page)
	}
	for _, s := range page.Items {
		fmt.Fprintf(opts.Stdout, "%s  %s  %s\n", s.Recipient, s.Reason, s.Source)
	}
	if page.NextCursor != nil && *page.NextCursor != "" {
		fmt.Fprintf(opts.Stdout, "\nmore: --cursor %s\n", *page.NextCursor)
	}
	return nil
}

// newSmsSenderIdCmd builds the `sms sender-id` subcommand tree — read and
// set the org's custom alphanumeric sender ID (the branded "from" label
// shown on supported destinations, where regulations permit).
func newSmsSenderIdCmd(opts *Options) *cobra.Command {
	cmd := &cobra.Command{
		Use:   "sender-id",
		Short: "Manage the org's custom SMS sender ID",
	}
	cmd.AddCommand(newSmsSenderIdGetCmd(opts))
	cmd.AddCommand(newSmsSenderIdSetCmd(opts))
	return cmd
}

func newSmsSenderIdGetCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:   "get",
		Short: "Show the current sender ID (custom value and effective default)",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			ctx := cmd.Context()
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			resp, err := apiClient.GetSenderIdV1SmsSenderIdGetWithResponse(ctx, &client.GetSenderIdV1SmsSenderIdGetParams{})
			if err != nil {
				return fmt.Errorf("sms sender-id API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			return printSenderId(opts, resp.JSON200, false)
		},
	}
}

func newSmsSenderIdSetCmd(opts *Options) *cobra.Command {
	var clear bool
	cmd := &cobra.Command{
		Use:   "set <value>",
		Short: "Set (or clear) the custom sender ID",
		Long: `hail sms sender-id set — set the org's custom alphanumeric sender ID.

The value must be 2-11 alphanumeric characters (no spaces or symbols).
Clear the custom sender ID (reverting to the platform default) with
either an empty value or --clear:

  hail sms sender-id set ACME
  hail sms sender-id set ""
  hail sms sender-id set --clear`,
		Args: cobra.MaximumNArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := cmd.Context()

			var value *string
			switch {
			case clear:
				if len(args) == 1 && args[0] != "" {
					return helpAndFail(cmd, "pass either a value or --clear, not both")
				}
				value = nil
			case len(args) == 1 && args[0] != "":
				value = &args[0]
			case len(args) == 1: // explicit empty string — clears
				value = nil
			default:
				return requireInputs(cmd, "<value> (or --clear)")
			}

			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			body := client.SenderIdPatch{CustomSenderId: value}
			resp, err := apiClient.PatchSenderIdV1SmsSenderIdPatchWithResponse(ctx, &client.PatchSenderIdV1SmsSenderIdPatchParams{}, body)
			if err != nil {
				return fmt.Errorf("sms sender-id API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			return printSenderId(opts, resp.JSON200, true)
		},
	}
	cmd.Flags().BoolVar(&clear, "clear", false, "Clear the custom sender ID (revert to the platform default)")
	return cmd
}

// printSenderId renders a SenderIdResponse. When justSet, leads with a
// confirmation banner reflecting whether a custom value is now in effect.
func printSenderId(opts *Options, s *client.SenderIdResponse, justSet bool) error {
	if opts.JSON {
		return printJSON(opts.Stdout, s)
	}
	custom := ""
	if s.CustomSenderId != nil {
		custom = *s.CustomSenderId
	}
	if justSet {
		if custom == "" {
			fmt.Fprintln(opts.Stdout, "✓ Custom sender ID cleared")
		} else {
			fmt.Fprintf(opts.Stdout, "✓ Custom sender ID set to %s\n", custom)
		}
	}
	if custom == "" {
		fmt.Fprintln(opts.Stdout, "  Custom:  (none)")
	} else {
		fmt.Fprintf(opts.Stdout, "  Custom:  %s\n", custom)
	}
	if s.EffectiveDefault != nil {
		fmt.Fprintf(opts.Stdout, "  Default: %s\n", *s.EffectiveDefault)
	}
	return nil
}

func newSmsSuppressionsDeleteCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:   "delete <number>",
		Short: "Remove a number from the opt-out list (manual correction only)",
		Args:  argsOrHelp(1, "<number>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := cmd.Context()
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			resp, err := apiClient.DeleteSmsSuppressionV1SmsSuppressionsNumberDeleteWithResponse(ctx, args[0], &client.DeleteSmsSuppressionV1SmsSuppressionsNumberDeleteParams{})
			if err != nil {
				return fmt.Errorf("sms suppressions API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusNoContent {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			fmt.Fprintf(opts.Stdout, "Removed %s from the opt-out list.\n", args[0])
			return nil
		},
	}
}
