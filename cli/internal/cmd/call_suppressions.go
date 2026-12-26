package cmd

import (
	"fmt"
	"net/http"

	"github.com/spf13/cobra"

	"github.com/hail-hq/hail/cli/internal/client"
)

// newCallSuppressionsCmd builds the `call suppressions` subcommand tree:
// list/delete against the org's call suppression list (people who asked on
// a call not to be called again).
func newCallSuppressionsCmd(opts *Options) *cobra.Command {
	cmd := &cobra.Command{
		Use:   "suppressions",
		Short: "Manage the numbers your calls may not reach",
	}
	cmd.AddCommand(newCallSuppressionsListCmd(opts))
	cmd.AddCommand(newCallSuppressionsDeleteCmd(opts))
	return cmd
}

func newCallSuppressionsListCmd(opts *Options) *cobra.Command {
	var (
		limit  int
		cursor string
	)
	cmd := &cobra.Command{
		Use:   "list",
		Short: "List numbers your calls may not reach (cursor-paginated)",
		Args:  argsOrHelp(0, ""),
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := cmd.Context()
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			resp, err := apiClient.ListCallSuppressionsV1CallsSuppressionsGetWithResponse(ctx, &client.ListCallSuppressionsV1CallsSuppressionsGetParams{
				Limit:  &limit,
				Cursor: strPtr(cursor),
			})
			if err != nil {
				return fmt.Errorf("call suppressions API: %w", err)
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

func newCallSuppressionsDeleteCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:   "delete <number>",
		Short: "Remove a number from the call suppression list (to fix a mistake)",
		Args:  argsOrHelp(1, "<number>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := cmd.Context()
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			resp, err := apiClient.DeleteCallSuppressionV1CallsSuppressionsNumberDeleteWithResponse(ctx, args[0], &client.DeleteCallSuppressionV1CallsSuppressionsNumberDeleteParams{})
			if err != nil {
				return fmt.Errorf("call suppressions API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusNoContent {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			fmt.Fprintf(opts.Stdout, "Removed %s from the suppression list.\n", args[0])
			return nil
		},
	}
}
