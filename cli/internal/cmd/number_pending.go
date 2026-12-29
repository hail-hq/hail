package cmd

import (
	"context"
	"fmt"
	"net/http"
	"text/tabwriter"

	"github.com/google/uuid"
	openapi_types "github.com/oapi-codegen/runtime/types"
	"github.com/spf13/cobra"

	"github.com/hail-hq/hail/cli/internal/client"
)

// newNumberPendingCmd builds `numbers pending`: numbers Hail buys once their
// documents are approved.
func newNumberPendingCmd(opts *Options) *cobra.Command {
	cmd := &cobra.Command{
		Use:   "pending",
		Short: "Numbers Hail buys once your documents are approved",
		Long: `hail numbers pending — let Hail buy a number once its documents are approved.

For an offer that "hail numbers quotes" lists as verification_required. Hail
buys that number on approval, or the closest one of the same type at the
quoted price or less. File the documents in the console. With no documents
sent for this number, an approval you already have buys it after 24 hours.`,
	}
	cmd.AddCommand(newNumberPendingCreateCmd(opts))
	cmd.AddCommand(newNumberPendingListCmd(opts))
	cmd.AddCommand(newNumberPendingCancelCmd(opts))
	return cmd
}

type numberPendingCreateFlags struct {
	quoteID  string
	subject  string
	expected int
	agentID  string
}

func newNumberPendingCreateCmd(opts *Options) *cobra.Command {
	f := &numberPendingCreateFlags{}
	cmd := &cobra.Command{
		Use:     "create",
		Short:   "Buy a quoted number once its documents are approved",
		Example: `  hail numbers pending create --quote-id 8b1f0c2e-... --subject-type person`,
		Args:    cobra.NoArgs,
		PreRunE: requireMarkedFlags,
		RunE: func(cmd *cobra.Command, _ []string) error {
			return runNumberPendingCreate(cmd.Context(), cmd, opts, f)
		},
	}
	cmd.Flags().StringVar(&f.quoteID, "quote-id", "", "The offer to buy (an id from hail numbers quotes; it may have expired)")
	cmd.Flags().StringVar(&f.subject, "subject-type", "", "Who the number is registered for: person or business")
	cmd.Flags().IntVar(&f.expected, "expected-total-cents", 0, "Refuse (409) if the quoted monthly plus setup price differs from this many cents")
	cmd.Flags().StringVar(&f.agentID, "agent-id", "", "The agent that answers the number's calls and texts once Hail buys it")
	_ = cmd.MarkFlagRequired("quote-id")
	_ = cmd.MarkFlagRequired("subject-type")
	return cmd
}

func runNumberPendingCreate(ctx context.Context, cmd *cobra.Command, opts *Options, f *numberPendingCreateFlags) error {
	quoteID, err := uuid.Parse(f.quoteID)
	if err != nil {
		return helpAndFail(cmd, "--quote-id must be a UUID")
	}
	if f.subject != "person" && f.subject != "business" {
		return helpAndFail(cmd, "--subject-type must be 'person' or 'business'")
	}
	body := client.PendingPurchaseCreate{
		QuoteId:     openapi_types.UUID(quoteID),
		SubjectType: client.PendingPurchaseCreateSubjectType(f.subject),
	}
	if cmd.Flags().Changed("expected-total-cents") {
		if f.expected < 0 {
			return helpAndFail(cmd, "--expected-total-cents must be 0 or more")
		}
		body.ExpectedTotalCents = &f.expected
	}
	if cmd.Flags().Changed("agent-id") {
		agentID, err := uuid.Parse(f.agentID)
		if err != nil {
			return helpAndFail(cmd, "--agent-id must be a UUID")
		}
		id := openapi_types.UUID(agentID)
		body.ConnectAgentId = &id
	}
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	resp, err := apiClient.CreatePendingPurchaseV1NumbersPendingPurchasesPostWithResponse(
		ctx, &client.CreatePendingPurchaseV1NumbersPendingPurchasesPostParams{}, body,
	)
	if err != nil {
		return fmt.Errorf("numbers API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusCreated || resp.JSON201 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	if opts.JSON {
		return printJSON(opts.Stdout, resp.JSON201)
	}
	p := resp.JSON201
	fmt.Fprintf(opts.Stdout, "✓ Hail buys %s once your documents are approved: %s\n", pendingNumber(p), p.Id.String())
	fmt.Fprintf(opts.Stdout, "  Setup and first month: %s or less\n", cents(p.AgreedCents))
	if p.ConnectAgentId != nil {
		fmt.Fprintf(opts.Stdout, "  Answered by agent: %s\n", p.ConnectAgentId.String())
	}
	return nil
}

func newNumberPendingListCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:     "list",
		Aliases: []string{"ls"},
		Short:   "List the numbers Hail buys on approval, waiting ones first",
		Long: `List the numbers Hail buys on approval, waiting ones first.

DOCUMENTS is the state of the verification that buys the number. Send documents
when it is "needed" or "rejected". "draft" is saved on hold until your plan or credit
covers it. "from <time>" is the earliest time Hail buys the number, once that
verification is approved.`,
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			return runNumberPendingList(cmd.Context(), opts)
		},
	}
}

func runNumberPendingList(ctx context.Context, opts *Options) error {
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	resp, err := apiClient.ListPendingPurchasesV1NumbersPendingPurchasesGetWithResponse(
		ctx, &client.ListPendingPurchasesV1NumbersPendingPurchasesGetParams{},
	)
	if err != nil {
		return fmt.Errorf("numbers API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	if opts.JSON {
		return printJSON(opts.Stdout, resp.JSON200)
	}
	if len(resp.JSON200.Items) == 0 {
		fmt.Fprintln(opts.Stdout, "(no pending purchases)")
		return nil
	}
	w := tabwriter.NewWriter(opts.Stdout, 0, 0, 2, ' ', 0)
	fmt.Fprintln(w, "ID\tNUMBER\tCOUNTRY\tTYPE\tFOR\tPRICE\tSTATE\tDOCUMENTS")
	for i := range resp.JSON200.Items {
		p := &resp.JSON200.Items[i]
		state := string(p.State)
		if p.StoppedReason != nil {
			state += " (" + string(*p.StoppedReason) + ")"
		}
		fmt.Fprintf(w, "%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n",
			p.Id.String(), pendingNumber(p), p.CountryCode, p.NumberType,
			string(p.SubjectType), cents(p.AgreedCents), state, pendingDocuments(p))
	}
	return w.Flush()
}

func newNumberPendingCancelCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:   "cancel <purchase-id>",
		Short: "Stop one: Hail does not buy the number (your verification stays)",
		Args:  argsOrHelp(1, "<purchase-id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			id, err := uuid.Parse(args[0])
			if err != nil {
				return fmt.Errorf("purchase id must be a full UUID")
			}
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			resp, err := apiClient.CancelPendingPurchaseV1NumbersPendingPurchasesPurchaseIdDeleteWithResponse(
				cmd.Context(), openapi_types.UUID(id),
				&client.CancelPendingPurchaseV1NumbersPendingPurchasesPurchaseIdDeleteParams{},
			)
			if err != nil {
				return fmt.Errorf("numbers API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusNoContent {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			if opts.JSON {
				return printJSON(opts.Stdout, map[string]any{"cancelled": true, "id": id.String()})
			}
			fmt.Fprintf(opts.Stdout, "✓ Hail will not buy this number: %s\n", id.String())
			return nil
		},
	}
}

// pendingDocuments is where the documents of a waiting purchase stand: the
// state of the verification that buys it, with the time from which it may when
// that is later, or "needed" when there is none.
func pendingDocuments(p *client.PendingPurchase) string {
	if p.State != client.PendingPurchaseStateWaiting {
		return "-"
	}
	if p.VerificationState == nil || *p.VerificationState == "" {
		return "needed"
	}
	if p.BuysAfter != nil {
		return *p.VerificationState + ", from " + p.BuysAfter.UTC().Format(utcTSLayout)
	}
	return *p.VerificationState
}

// pendingNumber is the number picked, or its kind when none was assigned.
func pendingNumber(p *client.PendingPurchase) string {
	if p.E164 != nil && *p.E164 != "" {
		return *p.E164
	}
	return "a " + p.NumberType + " number"
}
