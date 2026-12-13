package cmd

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"text/tabwriter"

	"github.com/google/uuid"
	openapi_types "github.com/oapi-codegen/runtime/types"
	"github.com/spf13/cobra"

	"github.com/hail-hq/hail/cli/internal/client"
)

// newEmailInboxCmd builds the `email inbox` subtree.
//
// An email inbox is a named address on one email domain, answered by its
// own agent. Subcommand verbs follow the API: list, create, update, delete.
func newEmailInboxCmd(opts *Options) *cobra.Command {
	cmd := &cobra.Command{
		Use:   "inbox",
		Short: "Manage email inboxes: named addresses on an email domain",
		Long: `hail email inbox: manage the email inboxes on an email domain.

An email inbox is a named address on one email domain. On the hail-mail
address it is <workspace>+<name>@<base>; on a custom domain it is
<name>@<domain>. Each email inbox can have its own agent. Without one, the
domain's own agent answers mail to it, as it does for any other address on
the domain.`,
	}
	cmd.AddCommand(newEmailInboxListCmd(opts))
	cmd.AddCommand(newEmailInboxCreateCmd(opts))
	cmd.AddCommand(newEmailInboxUpdateCmd(opts))
	cmd.AddCommand(newEmailInboxDeleteCmd(opts))
	return cmd
}

// --------------------------------------------------------------------------- //
// list
// --------------------------------------------------------------------------- //

func newEmailInboxListCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:     "list <domain-id>",
		Aliases: []string{"ls"},
		Short:   "List the email inboxes on an email domain (full UUID or 4+ char prefix)",
		Args:    argsOrHelp(1, "<domain-id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			domainID, err := resolveEmailDomainID(cmd.Context(), apiClient, args[0])
			if err != nil {
				return err
			}
			return runEmailInboxList(cmd.Context(), opts, domainID)
		},
	}
}

func runEmailInboxList(ctx context.Context, opts *Options, domainID uuid.UUID) error {
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	resp, err := apiClient.ListEmailInboxesV1EmailDomainsDomainIdInboxesGetWithResponse(
		ctx,
		openapi_types.UUID(domainID),
		&client.ListEmailInboxesV1EmailDomainsDomainIdInboxesGetParams{},
	)
	if err != nil {
		return fmt.Errorf("email-inbox API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	return printEmailInboxList(opts, resp.JSON200)
}

// --------------------------------------------------------------------------- //
// create
// --------------------------------------------------------------------------- //

type emailInboxCreateFlags struct {
	name  string
	agent string
	scope string
}

func newEmailInboxCreateCmd(opts *Options) *cobra.Command {
	f := &emailInboxCreateFlags{}
	cmd := &cobra.Command{
		Use:   "create <domain-id>",
		Short: "Add an email inbox to an email domain (full UUID or 4+ char prefix)",
		Long: `hail email inbox create: add a named email inbox to an email domain.

--name is 1 to 20 lowercase letters, digits or hyphens. On the hail-mail
address the email inbox is <workspace>+<name>@<base>; on a custom domain it is
<name>@<domain>. --agent picks the agent that answers mail to this email
inbox; without it, the domain's own agent answers. --scope says who that agent
answers: members (default) or anyone, with the same meaning as on
'hail email domain route'. A custom domain must be verified with inbound and
sending on before an agent can answer there.

Examples:
  hail email inbox create <domain-id> --name sales
  hail email inbox create <domain-id> --name support --agent <agent-id> --scope anyone`,
		Args:    argsOrHelp(1, "<domain-id>"),
		PreRunE: requireMarkedFlags,
		RunE: func(cmd *cobra.Command, args []string) error {
			if strings.TrimSpace(f.name) == "" {
				return requireInputs(cmd, "--name")
			}
			body := client.EmailInboxCreate{Name: f.name}
			if f.agent != "" {
				agentID, err := uuid.Parse(f.agent)
				if err != nil {
					return helpAndFail(cmd, fmt.Sprintf("--agent must be an agent UUID, not %q", f.agent))
				}
				id := openapi_types.UUID(agentID)
				body.AgentId = &id
			}
			if f.scope != "" {
				scope := client.EmailInboxCreateAgentScope(f.scope)
				if !scope.Valid() {
					return helpAndFail(cmd, "--scope must be 'members' or 'anyone'")
				}
				body.AgentScope = &scope
			}
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			domainID, err := resolveEmailDomainID(cmd.Context(), apiClient, args[0])
			if err != nil {
				return err
			}
			return runEmailInboxCreate(cmd.Context(), opts, domainID, body)
		},
	}
	cmd.Flags().StringVar(&f.name, "name", "", "Email inbox name: 1 to 20 lowercase letters, digits or hyphens")
	cmd.Flags().StringVar(&f.agent, "agent", "", "Agent id that answers mail to this email inbox (default: the domain's own agent)")
	cmd.Flags().StringVar(&f.scope, "scope", "", "Who the agent answers: members (default) or anyone")
	cmd.MarkFlagRequired("name")
	return cmd
}

func runEmailInboxCreate(
	ctx context.Context, opts *Options, domainID uuid.UUID, body client.EmailInboxCreate,
) error {
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	resp, err := apiClient.CreateEmailInboxV1EmailDomainsDomainIdInboxesPostWithResponse(
		ctx,
		openapi_types.UUID(domainID),
		&client.CreateEmailInboxV1EmailDomainsDomainIdInboxesPostParams{},
		body,
	)
	if err != nil {
		return fmt.Errorf("email-inbox API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusCreated || resp.JSON201 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	return printEmailInbox(opts, resp.JSON201)
}

// --------------------------------------------------------------------------- //
// update
// --------------------------------------------------------------------------- //

type emailInboxUpdateFlags struct {
	name       string
	agent      string
	clearAgent bool
	scope      string
}

func newEmailInboxUpdateCmd(opts *Options) *cobra.Command {
	var f emailInboxUpdateFlags
	cmd := &cobra.Command{
		Use:   "update <inbox-id>",
		Short: "Rename an email inbox, or change its agent and who the agent answers",
		Long: `hail email inbox update: change one email inbox.

--name renames it, so its address changes: mail to the old address no longer
reaches this email inbox. --agent picks the agent that answers mail to this email
inbox; --clear-agent hands it back to the domain's own agent. --scope says who
the agent answers: members or anyone. A new agent starts at members unless the
same call passes --scope. A flag left out keeps its value.`,
		Args: argsOrHelp(1, "<inbox-id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			id, err := uuid.Parse(args[0])
			if err != nil {
				return fmt.Errorf("invalid email inbox id %q: %w", args[0], err)
			}
			if f.clearAgent && f.agent != "" {
				return errors.New("use --agent or --clear-agent, not both")
			}
			body := map[string]any{}
			if cmd.Flags().Changed("name") {
				if strings.TrimSpace(f.name) == "" {
					return errors.New("--name cannot be empty")
				}
				body["name"] = f.name
			}
			if f.clearAgent {
				body["agent_id"] = nil
			} else if f.agent != "" {
				if _, err := uuid.Parse(f.agent); err != nil {
					return fmt.Errorf("--agent must be an agent UUID, not %q", f.agent)
				}
				body["agent_id"] = f.agent
			}
			if f.scope != "" {
				body["agent_scope"] = f.scope
			}
			if len(body) == 0 {
				return errors.New("pass --name, --agent, --clear-agent, or --scope")
			}
			return runEmailInboxUpdate(cmd.Context(), opts, id, body)
		},
	}
	cmd.Flags().StringVar(&f.name, "name", "", "New email inbox name: 1 to 20 lowercase letters, digits or hyphens")
	cmd.Flags().StringVar(&f.agent, "agent", "", "Agent id that answers mail to this email inbox")
	cmd.Flags().BoolVar(&f.clearAgent, "clear-agent", false, "Let the domain's own agent answer this email inbox again")
	cmd.Flags().StringVar(&f.scope, "scope", "", "Who the agent answers: members or anyone")
	return cmd
}

func runEmailInboxUpdate(ctx context.Context, opts *Options, id uuid.UUID, body map[string]any) error {
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	payload, err := json.Marshal(body)
	if err != nil {
		return err
	}
	resp, err := apiClient.PatchEmailInboxV1EmailInboxesInboxIdPatchWithBodyWithResponse(
		ctx,
		openapi_types.UUID(id),
		&client.PatchEmailInboxV1EmailInboxesInboxIdPatchParams{},
		"application/json",
		bytes.NewReader(payload),
	)
	if err != nil {
		return fmt.Errorf("email-inbox API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	return printEmailInbox(opts, resp.JSON200)
}

// --------------------------------------------------------------------------- //
// delete
// --------------------------------------------------------------------------- //

func newEmailInboxDeleteCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:     "delete <inbox-id>",
		Aliases: []string{"rm"},
		Short:   "Delete an email inbox. This cannot be undone.",
		Long: `hail email inbox delete: delete one email inbox. This cannot be undone.

Mail to its address then goes to the domain's own agent, like any other
address on the domain. Emails it already received stay in 'hail email list'.`,
		Args: argsOrHelp(1, "<inbox-id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			id, err := uuid.Parse(args[0])
			if err != nil {
				return fmt.Errorf("invalid email inbox id %q: %w", args[0], err)
			}
			return runEmailInboxDelete(cmd.Context(), opts, id)
		},
	}
}

func runEmailInboxDelete(ctx context.Context, opts *Options, id uuid.UUID) error {
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	resp, err := apiClient.DeleteEmailInboxV1EmailInboxesInboxIdDelete(
		ctx,
		openapi_types.UUID(id),
		&client.DeleteEmailInboxV1EmailInboxesInboxIdDeleteParams{},
	)
	if err != nil {
		return fmt.Errorf("email-inbox API: %w", err)
	}
	if resp.StatusCode != http.StatusNoContent {
		// Bodyless DELETE: drain into a buffer for the error message.
		buf := make([]byte, 1024)
		n, _ := resp.Body.Read(buf)
		_ = resp.Body.Close()
		return apiError(resp.StatusCode, buf[:n])
	}
	_ = resp.Body.Close()
	fmt.Fprintf(opts.Stdout, "✓ Email inbox %s deleted\n", id)
	return nil
}

// --------------------------------------------------------------------------- //
// printers
// --------------------------------------------------------------------------- //

func printEmailInbox(opts *Options, in *client.EmailInboxResponse) error {
	if opts.JSON {
		return printJSON(opts.Stdout, in)
	}
	fmt.Fprintf(opts.Stdout, "✓ Email inbox %s: %s\n", in.Name, in.Id.String())
	fmt.Fprintf(opts.Stdout, "  Address:      %s\n", in.Address)
	fmt.Fprintf(opts.Stdout, "  Email domain: %s\n", in.EmailDomainId.String())
	if in.AgentId != nil {
		fmt.Fprintf(opts.Stdout, "  Agent:        %s\n", in.AgentId.String())
		fmt.Fprintf(opts.Stdout, "  Answers:      %s\n", string(in.AgentScope))
	} else {
		fmt.Fprintln(opts.Stdout, "  Agent:        the domain's own agent")
	}
	return nil
}

func printEmailInboxList(opts *Options, body *client.EmailInboxListResponse) error {
	if opts.JSON {
		return printJSON(opts.Stdout, body)
	}
	if len(body.Items) == 0 {
		fmt.Fprintln(opts.Stdout, "(no email inboxes)")
		return nil
	}
	w := tabwriter.NewWriter(opts.Stdout, 0, 0, 2, ' ', 0)
	fmt.Fprintln(w, "ID\tNAME\tADDRESS\tAGENT\tANSWERS")
	for _, in := range body.Items {
		agent, answers := "domain", "-"
		if in.AgentId != nil {
			agent = in.AgentId.String()
			answers = string(in.AgentScope)
		}
		fmt.Fprintf(w, "%s\t%s\t%s\t%s\t%s\n", in.Id.String(), in.Name, in.Address, agent, answers)
	}
	return w.Flush()
}
