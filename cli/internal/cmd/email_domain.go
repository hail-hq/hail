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

// newEmailDomainCmd builds the `email domain` subtree.
//
// Self-hosters don't have the managed-cloud web console, so the CLI is
// the only way for them to register a hail-mail row or a custom domain.
// Subcommand verbs follow the API: register, list, get, verify, dns-check, delete, route,
// sending, address.
func newEmailDomainCmd(opts *Options) *cobra.Command {
	cmd := &cobra.Command{
		Use:   "domain",
		Short: "Manage email domain identities (send + receive)",
		Long: `hail email domain — manage the identities email is sent from and received on.

Two flavors of identity (POST body 'kind' field):

  hail_mail   <workspace>+<name>@<HAIL_MAIL_BASE_DOMAIN>, or <workspace>@<HAIL_MAIL_BASE_DOMAIN>
              without a name (operator-managed parent).
              Lands verified immediately; SES is never called.
  custom      Tenant DNS. SES returns 3 DKIM CNAMEs you must publish,
              then call 'verify' to flip the row to verified.`,
	}
	cmd.AddCommand(newEmailDomainRegisterCmd(opts))
	cmd.AddCommand(newEmailDomainListCmd(opts))
	cmd.AddCommand(newEmailDomainGetCmd(opts))
	cmd.AddCommand(newEmailDomainVerifyCmd(opts))
	cmd.AddCommand(newEmailDomainDnsCheckCmd(opts))
	cmd.AddCommand(newEmailDomainDeleteCmd(opts))
	cmd.AddCommand(newEmailDomainRouteCmd(opts))
	cmd.AddCommand(newEmailDomainSendingCmd(opts))
	cmd.AddCommand(newEmailDomainAddressCmd(opts))
	return cmd
}

// --------------------------------------------------------------------------- //
// register
// --------------------------------------------------------------------------- //

type emailDomainRegisterFlags struct {
	kind            string
	domain          string
	workspacePrefix string
	namePrefix      string
	// Values of the deprecated --local-prefix-user / --local-prefix-org.
	oldWorkspacePrefix string
	oldNamePrefix      string
	idemKey            string
}

func newEmailDomainRegisterCmd(opts *Options) *cobra.Command {
	f := &emailDomainRegisterFlags{}
	cmd := &cobra.Command{
		Use:   "register",
		Short: "Register a new email domain",
		Long: `hail email domain register — register a hail_mail or custom domain.

Examples:
  # Hail-mail using server env defaults (HAIL_MAIL_DEFAULT_USER_PREFIX):
  hail email domain register --kind hail_mail

  # Hail-mail with explicit prefixes (acme+amber@<base>):
  hail email domain register --kind hail_mail \
      --local-prefix-workspace acme --local-prefix-name amber

  # Hail-mail with no name (acme@<base>):
  hail email domain register --kind hail_mail \
      --local-prefix-workspace acme --local-prefix-name ""

  # Custom domain (returns DKIM CNAMEs to publish):
  hail email domain register --kind custom --domain acme.com`,
		Args:    cobra.NoArgs,
		PreRunE: requireMarkedFlags,
		RunE: func(cmd *cobra.Command, _ []string) error {
			return runEmailDomainRegister(cmd.Context(), cmd, opts, f)
		},
	}
	cmd.Flags().StringVar(&f.kind, "kind", "", "Identity kind: hail_mail or custom")
	cmd.Flags().StringVar(&f.domain, "domain", "", "DNS domain — required if --kind=custom; omit for --kind=hail_mail")
	cmd.Flags().StringVar(&f.workspacePrefix, "local-prefix-workspace", "", "Part before the '+' for kind=hail_mail. It names the workspace, held by one workspace only (falls back to HAIL_MAIL_DEFAULT_USER_PREFIX plus a per-organization token)")
	cmd.Flags().StringVar(&f.namePrefix, "local-prefix-name", "", "Part after the '+' for kind=hail_mail, a free name inside the workspace. Pass \"\" for no name (<workspace>@<base>). Omitted: a value derived from the organization id")
	// Old names of the two flags above, kept so existing scripts still work.
	cmd.Flags().StringVar(&f.oldWorkspacePrefix, "local-prefix-user", "", "Deprecated: use --local-prefix-workspace")
	_ = cmd.Flags().MarkDeprecated("local-prefix-user", "use --local-prefix-workspace")
	cmd.Flags().StringVar(&f.oldNamePrefix, "local-prefix-org", "", "Deprecated: use --local-prefix-name")
	_ = cmd.Flags().MarkDeprecated("local-prefix-org", "use --local-prefix-name")
	cmd.Flags().StringVar(&f.idemKey, "idempotency-key", "", "Defaults to a fresh UUID")
	cmd.MarkFlagRequired("kind")
	return cmd
}

func runEmailDomainRegister(
	ctx context.Context, cmd *cobra.Command, opts *Options, f *emailDomainRegisterFlags,
) error {
	if f.kind == "" {
		return requireInputs(cmd, "--kind")
	}
	if f.kind != "hail_mail" && f.kind != "custom" {
		return helpAndFail(cmd, "--kind must be 'hail_mail' or 'custom'")
	}
	if f.kind == "custom" && f.domain == "" {
		return requireInputs(cmd, "--domain (required when --kind=custom)")
	}
	if err := checkPrefixFlags(f.workspacePrefix, f.oldWorkspacePrefix, "--local-prefix-workspace", "--local-prefix-user"); err != nil {
		return helpAndFail(cmd, err.Error())
	}
	if err := checkPrefixFlags(f.namePrefix, f.oldNamePrefix, "--local-prefix-name", "--local-prefix-org"); err != nil {
		return helpAndFail(cmd, err.Error())
	}
	// An empty --local-prefix-name asks for no name; a name under the old flag contradicts it.
	if f.namePrefix == "" && cmd.Flags().Changed("local-prefix-name") && strings.TrimSpace(f.oldNamePrefix) != "" {
		return helpAndFail(cmd, "--local-prefix-org is the deprecated name of --local-prefix-name; pass only --local-prefix-name")
	}
	if f.kind == "custom" {
		var set []string
		for _, p := range []struct{ flag, value string }{
			{"--local-prefix-workspace", f.workspacePrefix},
			{"--local-prefix-user", f.oldWorkspacePrefix},
			{"--local-prefix-name", f.namePrefix},
			{"--local-prefix-org", f.oldNamePrefix},
		} {
			if p.value != "" {
				set = append(set, p.flag)
			}
		}
		if len(set) > 0 {
			verb := "are"
			if len(set) == 1 {
				verb = "is"
			}
			return helpAndFail(cmd, fmt.Sprintf("%s %s not allowed with --kind=custom", strings.Join(set, "/"), verb))
		}
	}

	body := client.EmailDomainCreate{
		Kind:                 client.EmailDomainCreateKind(f.kind),
		Domain:               strPtr(f.domain),
		LocalPrefixWorkspace: strPtr(f.workspacePrefix),
		LocalPrefixName:      strPtr(f.namePrefix),
	}
	// An empty --local-prefix-name asks for no name: <workspace>@<base>.
	if f.namePrefix == "" && cmd.Flags().Changed("local-prefix-name") {
		body.LocalPrefixName = &f.namePrefix
	}
	// A deprecated flag used alone is sent under its old key, so a server
	// from before the rename still accepts it.
	if f.workspacePrefix == "" {
		body.LocalPrefixUser = strPtr(f.oldWorkspacePrefix)
	}
	if f.namePrefix == "" && body.LocalPrefixName == nil {
		body.LocalPrefixOrg = strPtr(f.oldNamePrefix)
	}

	apiClient, err := opts.newClientWithIdempotency(f.idemKey)
	if err != nil {
		return err
	}

	resp, err := apiClient.CreateEmailDomainV1EmailDomainsPostWithResponse(
		ctx, &client.CreateEmailDomainV1EmailDomainsPostParams{}, body,
	)
	if err != nil {
		return fmt.Errorf("email-domain API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusCreated || resp.JSON201 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}

	return printEmailDomain(opts, resp.JSON201)
}

// --------------------------------------------------------------------------- //
// list
// --------------------------------------------------------------------------- //

type emailDomainListFlags struct {
	limit  int
	cursor string
}

func newEmailDomainListCmd(opts *Options) *cobra.Command {
	f := &emailDomainListFlags{}
	cmd := &cobra.Command{
		Use:     "list",
		Aliases: []string{"ls"},
		Short:   "List email domains for the calling org",
		Args:    cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			return runEmailDomainList(cmd.Context(), opts, f)
		},
	}
	cmd.Flags().IntVar(&f.limit, "limit", 50, "Page size (1..200)")
	cmd.Flags().StringVar(&f.cursor, "cursor", "", "Resume from a previous next_cursor")
	return cmd
}

func runEmailDomainList(
	ctx context.Context, opts *Options, f *emailDomainListFlags,
) error {
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	params := &client.ListEmailDomainsV1EmailDomainsGetParams{
		Limit:  &f.limit,
		Cursor: strPtr(f.cursor),
	}
	resp, err := apiClient.ListEmailDomainsV1EmailDomainsGetWithResponse(ctx, params)
	if err != nil {
		return fmt.Errorf("email-domain API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	return printEmailDomainList(opts, resp.JSON200)
}

// --------------------------------------------------------------------------- //
// get
// --------------------------------------------------------------------------- //

func newEmailDomainGetCmd(opts *Options) *cobra.Command {
	cmd := &cobra.Command{
		Use:   "get <id>",
		Short: "Fetch one email domain by id (full UUID or 4+ char prefix)",
		Args:  argsOrHelp(1, "<id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			id, err := resolveEmailDomainID(cmd.Context(), apiClient, args[0])
			if err != nil {
				return err
			}
			return runEmailDomainGet(cmd.Context(), opts, id)
		},
	}
	return cmd
}

func runEmailDomainGet(ctx context.Context, opts *Options, id uuid.UUID) error {
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	resp, err := apiClient.GetEmailDomainV1EmailDomainsDomainIdGetWithResponse(
		ctx,
		openapi_types.UUID(id),
		&client.GetEmailDomainV1EmailDomainsDomainIdGetParams{},
	)
	if err != nil {
		return fmt.Errorf("email-domain API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	return printEmailDomain(opts, resp.JSON200)
}

// --------------------------------------------------------------------------- //
// verify
// --------------------------------------------------------------------------- //

func newEmailDomainVerifyCmd(opts *Options) *cobra.Command {
	cmd := &cobra.Command{
		Use:   "verify <id>",
		Short: "Re-poll the email provider for a custom row's verification status (full UUID or 4+ char prefix)",
		Args:  argsOrHelp(1, "<id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			id, err := resolveEmailDomainID(cmd.Context(), apiClient, args[0])
			if err != nil {
				return err
			}
			return runEmailDomainVerify(cmd.Context(), opts, id)
		},
	}
	return cmd
}

func runEmailDomainVerify(ctx context.Context, opts *Options, id uuid.UUID) error {
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	resp, err := apiClient.VerifyEmailDomainV1EmailDomainsDomainIdVerifyPostWithResponse(
		ctx,
		openapi_types.UUID(id),
		&client.VerifyEmailDomainV1EmailDomainsDomainIdVerifyPostParams{},
	)
	if err != nil {
		return fmt.Errorf("email-domain API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	return printEmailDomain(opts, resp.JSON200)
}

// --------------------------------------------------------------------------- //
// dns-check
// --------------------------------------------------------------------------- //

func newEmailDomainDnsCheckCmd(opts *Options) *cobra.Command {
	cmd := &cobra.Command{
		Use:   "dns-check <id>",
		Short: "Guided DNS check: detect the DNS host and confirm published records (full UUID or 4+ char prefix)",
		Args:  argsOrHelp(1, "<id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			id, err := resolveEmailDomainID(cmd.Context(), apiClient, args[0])
			if err != nil {
				return err
			}
			return runEmailDomainDnsCheck(cmd.Context(), opts, id)
		},
	}
	return cmd
}

func runEmailDomainDnsCheck(ctx context.Context, opts *Options, id uuid.UUID) error {
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	resp, err := apiClient.DnsCheckEmailDomainV1EmailDomainsDomainIdDnsCheckGetWithResponse(
		ctx,
		openapi_types.UUID(id),
		&client.DnsCheckEmailDomainV1EmailDomainsDomainIdDnsCheckGetParams{},
	)
	if err != nil {
		return fmt.Errorf("email-domain API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	return printEmailDomainDnsCheck(opts, resp.JSON200)
}

// --------------------------------------------------------------------------- //
// delete
// --------------------------------------------------------------------------- //

func newEmailDomainDeleteCmd(opts *Options) *cobra.Command {
	cmd := &cobra.Command{
		Use:     "delete <id>",
		Aliases: []string{"rm"},
		Short:   "Delete an email domain (full UUID or 4+ char prefix). Also drops the SES identity for custom rows.",
		Args:    argsOrHelp(1, "<id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			id, err := resolveEmailDomainID(cmd.Context(), apiClient, args[0])
			if err != nil {
				return err
			}
			return runEmailDomainDelete(cmd.Context(), opts, id)
		},
	}
	return cmd
}

func runEmailDomainDelete(ctx context.Context, opts *Options, id uuid.UUID) error {
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	resp, err := apiClient.DeleteEmailDomainV1EmailDomainsDomainIdDelete(
		ctx,
		openapi_types.UUID(id),
		&client.DeleteEmailDomainV1EmailDomainsDomainIdDeleteParams{},
	)
	if err != nil {
		return fmt.Errorf("email-domain API: %w", err)
	}
	if resp.StatusCode != http.StatusNoContent {
		// Bodyless DELETE — drain into a buffer for the error message.
		buf := make([]byte, 1024)
		n, _ := resp.Body.Read(buf)
		_ = resp.Body.Close()
		return apiError(resp.StatusCode, buf[:n])
	}
	_ = resp.Body.Close()
	fmt.Fprintf(opts.Stdout, "✓ Email domain %s deleted\n", id)
	return nil
}

// --------------------------------------------------------------------------- //
// route
// --------------------------------------------------------------------------- //

type emailDomainRouteFlags struct {
	agent string
	scope string
	clear bool
}

func newEmailDomainRouteCmd(opts *Options) *cobra.Command {
	var f emailDomainRouteFlags
	cmd := &cobra.Command{
		Use:   "route <id>",
		Short: "Choose which agent answers mail to this address, and who it answers",
		Long: `hail email domain route: make an agent answer inbound mail.

A new agent starts at members unless the same call passes --scope.
--scope members (default): verified members of the organization whose mail
passes DMARC, and a caller answering the email their call sent them, who gets
the same tools the agent has on calls. --scope anyone: every sender whose mail
passes DMARC and the spam checks. With anyone, a stranger can make the agent
use its tools. Mail without a DMARC pass gets no reply. A custom domain must be
verified with inbound and sending on. Routing an agent's first address turns on
its Email.`,
		Args: cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			id, err := uuid.Parse(args[0])
			if err != nil {
				return fmt.Errorf("invalid email domain id %q: %w", args[0], err)
			}
			if f.clear && f.agent != "" {
				return errors.New("use --agent or --clear, not both")
			}
			body := map[string]any{}
			if f.clear {
				body["email_agent_id"] = nil
			} else if f.agent != "" {
				body["email_agent_id"] = f.agent
			}
			if f.scope != "" {
				body["email_agent_scope"] = f.scope
			}
			if len(body) == 0 {
				return errors.New("pass --agent, --clear, or --scope")
			}
			return runEmailDomainRoute(cmd.Context(), opts, id, body)
		},
	}
	cmd.Flags().StringVar(&f.agent, "agent", "", "Agent id that answers mail to this address")
	cmd.Flags().StringVar(&f.scope, "scope", "", "Who the agent answers: members or anyone")
	cmd.Flags().BoolVar(&f.clear, "clear", false, "Stop agent replies on this address")
	return cmd
}

func newEmailDomainSendingCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:   "sending <id> on|off",
		Short: "Turn sending from a custom domain on or off",
		Long: `hail email domain sending: turn sending from a custom domain on or off.

off: agents and sends without --from stop picking the domain, a send that
names it is refused, and its email agent stops replying. Mail to the domain
still arrives. A domain that has sent email cannot be deleted, so turning it
off is how to retire it. on: the domain sends again. Only custom domains have
this switch.`,
		Args:      cobra.ExactArgs(2),
		ValidArgs: []string{"on", "off"},
		RunE: func(cmd *cobra.Command, args []string) error {
			id, err := uuid.Parse(args[0])
			if err != nil {
				return fmt.Errorf("invalid email domain id %q: %w", args[0], err)
			}
			var on bool
			switch args[1] {
			case "on":
				on = true
			case "off":
				on = false
			default:
				return fmt.Errorf("say on or off, not %q", args[1])
			}
			return runEmailDomainRoute(cmd.Context(), opts, id, map[string]any{"sends_enabled": on})
		},
	}
}

// --------------------------------------------------------------------------- //
// address
// --------------------------------------------------------------------------- //

type emailDomainAddressFlags struct {
	workspacePrefix string
	namePrefix      string
}

func newEmailDomainAddressCmd(opts *Options) *cobra.Command {
	var f emailDomainAddressFlags
	cmd := &cobra.Command{
		Use:   "address <id>",
		Short: "Change the hail-mail address",
		Long: `hail email domain address: change the workspace's hail-mail address.

The address is <workspace>+<name>@<base>, or <workspace>@<base> without a
name. --local-prefix-name "" removes the name. A flag left out keeps its part.
Mail sent to the old address no longer arrives, so tell the people who write
to it. Custom domains have no prefixes.`,
		Args: cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			id, err := uuid.Parse(args[0])
			if err != nil {
				return fmt.Errorf("invalid email domain id %q: %w", args[0], err)
			}
			body := map[string]any{}
			if cmd.Flags().Changed("local-prefix-workspace") {
				if strings.TrimSpace(f.workspacePrefix) == "" {
					return errors.New("--local-prefix-workspace cannot be empty")
				}
				body["local_prefix_workspace"] = f.workspacePrefix
			}
			if cmd.Flags().Changed("local-prefix-name") {
				if f.namePrefix == "" {
					body["local_prefix_name"] = nil
				} else {
					body["local_prefix_name"] = f.namePrefix
				}
			}
			if len(body) == 0 {
				return errors.New("pass --local-prefix-workspace or --local-prefix-name")
			}
			return runEmailDomainRoute(cmd.Context(), opts, id, body)
		},
	}
	cmd.Flags().StringVar(&f.workspacePrefix, "local-prefix-workspace", "", "New part before the '+'. It names the workspace, held by one workspace only")
	cmd.Flags().StringVar(&f.namePrefix, "local-prefix-name", "", "New part after the '+', a free name inside the workspace. Pass \"\" for no name (<workspace>@<base>)")
	return cmd
}

func runEmailDomainRoute(ctx context.Context, opts *Options, id uuid.UUID, body map[string]any) error {
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	payload, err := json.Marshal(body)
	if err != nil {
		return err
	}
	resp, err := apiClient.PatchEmailDomainV1EmailDomainsDomainIdPatchWithBodyWithResponse(
		ctx,
		openapi_types.UUID(id),
		&client.PatchEmailDomainV1EmailDomainsDomainIdPatchParams{},
		"application/json",
		bytes.NewReader(payload),
	)
	if err != nil {
		return fmt.Errorf("email-domain API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	return printEmailDomain(opts, resp.JSON200)
}

// --------------------------------------------------------------------------- //
// printers
// --------------------------------------------------------------------------- //

func printEmailDomain(opts *Options, sd *client.EmailDomainResponse) error {
	if opts.JSON {
		return printJSON(opts.Stdout, sd)
	}
	fmt.Fprintf(opts.Stdout, "✓ Email domain %s: %s\n", string(sd.Kind), sd.Id.String())
	fmt.Fprintf(opts.Stdout, "  Domain:       %s\n", sd.Domain)
	// A server from before the rename sends only the old names.
	if p := firstNonEmpty(sd.LocalPrefixWorkspace, sd.LocalPrefixUser); p != "" {
		fmt.Fprintf(opts.Stdout, "  Workspace:    %s\n", p)
	}
	if p := firstNonEmpty(sd.LocalPrefixName, sd.LocalPrefixOrg); p != "" {
		fmt.Fprintf(opts.Stdout, "  Name:         %s\n", p)
	}
	fmt.Fprintf(opts.Stdout, "  Verification: %s\n", string(sd.VerificationStatus))
	if sd.Kind == client.Custom {
		sending := "on"
		if sd.SendsEnabled != nil && !*sd.SendsEnabled {
			sending = "off"
		}
		fmt.Fprintf(opts.Stdout, "  Sending:      %s\n", sending)
	}
	if sd.EmailAgentId != nil {
		fmt.Fprintf(opts.Stdout, "  Agent:        %s\n", sd.EmailAgentId.String())
		if sd.EmailAgentScope != nil {
			fmt.Fprintf(opts.Stdout, "  Answers:      %s\n", string(*sd.EmailAgentScope))
		}
	}
	if len(sd.DnsRecords) > 0 {
		fmt.Fprintln(opts.Stdout, "  Publish these CNAMEs at your DNS provider:")
		w := tabwriter.NewWriter(opts.Stdout, 0, 0, 2, ' ', 0)
		fmt.Fprintln(w, "    TYPE\tNAME\tVALUE")
		for _, r := range sd.DnsRecords {
			typ := "CNAME"
			if r.Type != nil {
				typ = string(*r.Type)
			}
			fmt.Fprintf(w, "    %s\t%s\t%s\n", typ, r.Name, r.Value)
		}
		_ = w.Flush()
	}
	return nil
}

func printEmailDomainDnsCheck(opts *Options, check *client.EmailDomainDnsCheck) error {
	if opts.JSON {
		return printJSON(opts.Stdout, check)
	}

	if !check.LookupOk {
		// A lookup failed or the check timed out: dns_provider, zone,
		// every record's observed, and dmarc are not reliable. Don't
		// print any of it — printing "not found"/"not observed" would
		// tell the customer their records are missing when Hail simply
		// couldn't check.
		fmt.Fprintln(opts.Stdout, "DNS check could not be completed. Try again in a minute.")
		return nil
	}

	// A hail_mail row: that domain is Hail's, not the customer's, so a
	// "DMARC: not found" line would point them at the wrong DNS zone.
	isHailMail := check.Kind == client.EmailDomainDnsCheckKindHailMail

	if check.DnsProvider == nil {
		fmt.Fprintln(opts.Stdout, "DNS host: not recognised")
	} else {
		fmt.Fprintf(opts.Stdout, "DNS host: %s — %s\n", check.DnsProvider.Name, check.DnsProvider.DnsUrl)
		if check.DnsProvider.Note != nil && *check.DnsProvider.Note != "" {
			fmt.Fprintln(opts.Stdout, *check.DnsProvider.Note)
		}
	}

	if len(check.Records) > 0 {
		w := tabwriter.NewWriter(opts.Stdout, 0, 0, 2, ' ', 0)
		fmt.Fprintln(w, "TYPE\tNAME\tVALUE\tSEEN")
		for _, r := range check.Records {
			typ := "CNAME"
			if r.Type != nil {
				typ = string(*r.Type)
			}
			// nil: this record's own lookup failed — "could not check",
			// which must not read as "no".
			seen := "?"
			if r.Observed != nil {
				seen = "no"
				if *r.Observed {
					seen = "yes"
				}
			}
			fmt.Fprintf(w, "%s\t%s\t%s\t%s\n", typ, r.Name, r.Value, seen)
		}
		_ = w.Flush()
	}

	if isHailMail {
		return nil
	}

	if check.Dmarc.Present {
		fmt.Fprintln(opts.Stdout, "DMARC: found")
	} else if check.Dmarc.Suggested != nil {
		s := check.Dmarc.Suggested
		fmt.Fprintf(opts.Stdout, "DMARC: not found — add TXT %s %q\n", s.Name, s.Value)
	} else {
		fmt.Fprintln(opts.Stdout, "DMARC: not found")
	}
	return nil
}

func printEmailDomainList(opts *Options, body *client.EmailDomainListResponse) error {
	if opts.JSON {
		return printJSON(opts.Stdout, body)
	}
	if len(body.Items) == 0 {
		fmt.Fprintln(opts.Stdout, "(no email domains)")
	} else {
		w := tabwriter.NewWriter(opts.Stdout, 0, 0, 2, ' ', 0)
		fmt.Fprintln(w, "ID\tKIND\tDOMAIN\tSTATUS")
		for _, sd := range body.Items {
			fmt.Fprintf(
				w, "%s\t%s\t%s\t%s\n",
				sd.Id.String(),
				string(sd.Kind),
				sd.Domain,
				string(sd.VerificationStatus),
			)
		}
		_ = w.Flush()
	}
	// Printed even on an empty page: with no domains at all it reveals the
	// hail-mail address a first send would mint, which exists nowhere else
	// until that send happens.
	if body.DefaultFrom != nil && *body.DefaultFrom != "" {
		fmt.Fprintf(opts.Stdout, "\nSends with no --from go out as: %s\n", *body.DefaultFrom)
	} else if len(body.Items) > 0 {
		// Covers both "several verified custom domains, pick one" and "nothing
		// verified yet, so no --from is valid either" — the API returns a
		// null default_from for each, and only the first is fixable by
		// passing --from.
		fmt.Fprintln(opts.Stdout, "\nNo default sender — a send without --from is rejected.")
	}
	if body.NextCursor != nil && *body.NextCursor != "" {
		fmt.Fprintf(opts.Stdout, "\nMore: --cursor %s\n", *body.NextCursor)
	}
	return nil
}

// firstNonEmpty returns the first set, non-empty value.
func firstNonEmpty(values ...*string) string {
	for _, v := range values {
		if v != nil && *v != "" {
			return *v
		}
	}
	return ""
}

// checkPrefixFlags refuses a prefix flag and its deprecated name with
// different values. One value under both names is fine; the server folds
// case and spaces the same way.
func checkPrefixFlags(value, oldValue, flag, oldFlag string) error {
	if value != "" && oldValue != "" && !strings.EqualFold(strings.TrimSpace(value), strings.TrimSpace(oldValue)) {
		return fmt.Errorf("%s is the deprecated name of %s; pass only %s", oldFlag, flag, flag)
	}
	return nil
}
