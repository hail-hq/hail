package cmd

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"text/tabwriter"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/google/uuid"
	openapi_types "github.com/oapi-codegen/runtime/types"
	"github.com/spf13/cobra"

	"github.com/hail-hq/hail/cli/internal/client"
)

// newKnowledgeCmd builds `hail knowledge`: the documents saved agents
// answer calls, texts and email from (agents need --knowledge). The
// knowledge base comes with a Pro, Business or Enterprise plan on Hail's cloud (the
// operator turns it on when self-hosted); without it search returns the
// API's 403 message, and added files are held until it is on.
func newKnowledgeCmd(opts *Options) *cobra.Command {
	cmd := &cobra.Command{
		Use:   "knowledge",
		Short: "Manage the knowledge base agents answer from",
		Long: `hail knowledge: documents your agents answer calls, texts and email from.

Add a PDF (with text, not a scan), DOCX, TXT, Markdown, CSV or XLSX file.
Hail reads it in the background: 'pending', then 'ready' or 'failed'.
Before the workspace has the knowledge base, a file is 'held' and read
once it is on.
Turn an agent on with 'hail agents update <id> --knowledge'.

Hail tags each file with its brands and serial IDs (model or product
codes). Change them with 'hail knowledge tag'.

Example:
  hail knowledge add manual.pdf
  hail knowledge search "error E-204"
  hail knowledge tag <id> --brand "Northgate Solar" --serial-id NX-3600
  hail knowledge list --serial-id "nx 3600"`,
	}
	cmd.AddCommand(newKnowledgeAddCmd(opts))
	cmd.AddCommand(newKnowledgeListCmd(opts))
	cmd.AddCommand(newKnowledgeGetCmd(opts))
	cmd.AddCommand(newKnowledgeDeleteCmd(opts))
	cmd.AddCommand(newKnowledgeSearchCmd(opts))
	cmd.AddCommand(newKnowledgeTagCmd(opts))
	cmd.AddCommand(newKnowledgeFindTagsCmd(opts))
	return cmd
}

// knowledgeMaxBytes is the API's ceiling for one knowledge file (25 MB); a
// workspace's own limit, the link's max_bytes, may be lower.
const knowledgeMaxBytes = 25 * 1024 * 1024

// knowledgeTypes maps a file extension to the MIME type the API accepts.
var knowledgeTypes = map[string]string{
	".pdf":      "application/pdf",
	".docx":     "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
	".xlsx":     "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
	".txt":      "text/plain",
	".md":       "text/markdown",
	".markdown": "text/markdown",
	".csv":      "text/csv",
}

type knowledgeAddFlags struct {
	name        string
	contentType string
}

func newKnowledgeAddCmd(opts *Options) *cobra.Command {
	f := &knowledgeAddFlags{}
	cmd := &cobra.Command{
		Use:   "add <file>",
		Short: "Upload a file and add it to the knowledge base",
		Args:  argsOrHelp(1, "<file>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			return runKnowledgeAdd(cmd.Context(), opts, f, args[0])
		},
	}
	cmd.Flags().StringVar(&f.name, "name", "", "Display name (default: the file name)")
	cmd.Flags().StringVar(&f.contentType, "content-type", "", "MIME type (default: from the extension: .pdf .docx .xlsx .txt .md .csv)")
	return cmd
}

func runKnowledgeAdd(ctx context.Context, opts *Options, f *knowledgeAddFlags, path string) error {
	contentType := f.contentType
	if contentType == "" {
		contentType = knowledgeTypes[strings.ToLower(filepath.Ext(path))]
		if contentType == "" {
			return fmt.Errorf("cannot tell the type of %s; pass --content-type", path)
		}
	}
	// Before any request: a file over every workspace's limit would only use
	// up an upload link.
	info, err := os.Stat(path)
	if err != nil {
		return fmt.Errorf("read %s: %w", path, err)
	}
	if info.Size() > knowledgeMaxBytes {
		return fmt.Errorf("%s is %d bytes; a knowledge file is at most %d bytes", path, info.Size(), knowledgeMaxBytes)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return fmt.Errorf("read %s: %w", path, err)
	}
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	link, err := apiClient.CreateFileUploadWithResponse(ctx, &client.CreateFileUploadParams{}, client.FileUploadCreate{
		Purpose:     client.FileUploadCreatePurposeKnowledgeDocument,
		Filename:    filepath.Base(path),
		ContentType: contentType,
	})
	if err != nil {
		return fmt.Errorf("uploads API: %w", err)
	}
	if link.HTTPResponse.StatusCode != http.StatusCreated || link.JSON201 == nil {
		return apiError(link.HTTPResponse.StatusCode, link.Body)
	}
	if len(data) > link.JSON201.MaxBytes {
		return fmt.Errorf("%s is %d bytes; the workspace takes files up to %d bytes", path, len(data), link.JSON201.MaxBytes)
	}
	if err := putUpload(ctx, link.JSON201.UploadUrl, data); err != nil {
		return err
	}
	body := client.KnowledgeDocumentCreate{UploadId: link.JSON201.Id, Name: strPtr(f.name)}
	resp, err := apiClient.CreateKnowledgeDocumentWithResponse(ctx, &client.CreateKnowledgeDocumentParams{}, body)
	if err != nil {
		return fmt.Errorf("knowledge API: %w", err)
	}
	if resp.HTTPResponse.StatusCode != http.StatusCreated || resp.JSON201 == nil {
		return apiError(resp.HTTPResponse.StatusCode, resp.Body)
	}
	return printKnowledgeDocument(opts, resp.JSON201, "added")
}

// putUpload sends the bytes to a one-time upload link. The link's token is
// its only credential: no Authorization header goes with it.
func putUpload(ctx context.Context, url string, data []byte) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodPut, url, bytes.NewReader(data))
	if err != nil {
		return fmt.Errorf("upload: %w", err)
	}
	req.Header.Set("Content-Type", "application/octet-stream")
	resp, err := (&http.Client{Timeout: 10 * time.Minute}).Do(req)
	if err != nil {
		return fmt.Errorf("upload: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(resp.Body)
		return apiError(resp.StatusCode, body)
	}
	return nil
}

type knowledgeListFlags struct {
	limit    int
	cursor   string
	all      bool
	brand    string
	serialID string
}

func newKnowledgeListCmd(opts *Options) *cobra.Command {
	f := &knowledgeListFlags{}
	cmd := &cobra.Command{
		Use:     "list",
		Aliases: []string{"ls"},
		Short:   "List knowledge documents, newest first",
		Args:    cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			for _, name := range []string{"brand", "serial-id"} {
				if cmd.Flags().Changed(name) {
					if v, _ := cmd.Flags().GetString(name); strings.TrimSpace(v) == "" {
						return fmt.Errorf("--%s needs a value", name)
					}
				}
			}
			items, next, err := walkCursor(f.all, f.cursor, opts.Stderr, "documents",
				func(cursor string) (cursorPage[client.KnowledgeDocumentResponse], error) {
					params := &client.ListKnowledgeDocumentsParams{Cursor: strPtr(cursor), Limit: &f.limit}
					if f.brand != "" {
						t := client.ListKnowledgeDocumentsParamsTagTypeBrand
						params.TagType, params.TagValue = &t, &f.brand
					} else if f.serialID != "" {
						t := client.ListKnowledgeDocumentsParamsTagTypeSerialId
						params.TagType, params.TagValue = &t, &f.serialID
					}
					resp, err := apiClient.ListKnowledgeDocumentsWithResponse(cmd.Context(), params)
					if err != nil {
						return cursorPage[client.KnowledgeDocumentResponse]{}, fmt.Errorf("knowledge API: %w", err)
					}
					if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
						return cursorPage[client.KnowledgeDocumentResponse]{}, apiError(resp.HTTPResponse.StatusCode, resp.Body)
					}
					return cursorPage[client.KnowledgeDocumentResponse]{items: resp.JSON200.Items, nextCursor: resp.JSON200.NextCursor}, nil
				})
			if err != nil {
				return err
			}
			if opts.JSON {
				return printJSON(opts.Stdout, client.KnowledgeDocumentListResponse{Items: items, NextCursor: next})
			}
			w := tabwriter.NewWriter(opts.Stdout, 0, 4, 2, ' ', 0)
			fmt.Fprintln(w, "ID\tNAME\tSTATUS\tPIECES\tSIZE")
			for _, d := range items {
				fmt.Fprintf(w, "%s\t%s\t%s\t%d\t%d\n", d.Id.String(), d.Name, d.Status, d.PieceCount, d.SizeBytes)
			}
			if err := w.Flush(); err != nil {
				return err
			}
			if next != nil && *next != "" {
				fmt.Fprintf(opts.Stderr, "More: --cursor %s\n", *next)
			}
			return nil
		},
	}
	cmd.Flags().IntVar(&f.limit, "limit", 50, "Page size (1..100)")
	cmd.Flags().StringVar(&f.cursor, "cursor", "", "Resume from a previous next_cursor")
	cmd.Flags().BoolVar(&f.all, "all", false, "Walk every page")
	cmd.Flags().StringVar(&f.brand, "brand", "", "Only documents with this brand (any case)")
	cmd.Flags().StringVar(&f.serialID, "serial-id", "", "Only documents with this serial ID (any spelling: \"nx 3600\" finds NX-3600)")
	cmd.MarkFlagsMutuallyExclusive("brand", "serial-id")
	return cmd
}

func newKnowledgeGetCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:   "get <id>",
		Short: "Show one knowledge document and its status",
		Args:  argsOrHelp(1, "<id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			id, err := uuid.Parse(args[0])
			if err != nil {
				return fmt.Errorf("document id must be a UUID: %w", err)
			}
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			resp, err := apiClient.GetKnowledgeDocumentWithResponse(
				cmd.Context(), openapi_types.UUID(id), &client.GetKnowledgeDocumentParams{})
			if err != nil {
				return fmt.Errorf("knowledge API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			return printKnowledgeDocument(opts, resp.JSON200, "")
		},
	}
}

func newKnowledgeDeleteCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:   "delete <id>",
		Short: "Delete a knowledge document, its file and its pieces",
		Args:  argsOrHelp(1, "<id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			id, err := uuid.Parse(args[0])
			if err != nil {
				return fmt.Errorf("document id must be a UUID: %w", err)
			}
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			resp, err := apiClient.DeleteKnowledgeDocumentWithResponse(
				cmd.Context(), openapi_types.UUID(id), &client.DeleteKnowledgeDocumentParams{})
			if err != nil {
				return fmt.Errorf("knowledge API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusNoContent {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			if !opts.JSON {
				fmt.Fprintf(opts.Stdout, "✓ Document %s deleted\n", id)
			}
			return nil
		},
	}
}

func newKnowledgeSearchCmd(opts *Options) *cobra.Command {
	var limit int
	cmd := &cobra.Command{
		Use:   "search <query>",
		Short: "Search the knowledge base the way agents do",
		Args:  argsOrHelp(1, "<query>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			resp, err := apiClient.SearchKnowledgeWithResponse(cmd.Context(), &client.SearchKnowledgeParams{},
				client.KnowledgeSearchRequest{Query: args[0], Limit: &limit})
			if err != nil {
				return fmt.Errorf("knowledge API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			if opts.JSON {
				return printJSON(opts.Stdout, resp.JSON200)
			}
			if len(resp.JSON200.Results) == 0 {
				fmt.Fprintln(opts.Stdout, "No match.")
			}
			for i, r := range resp.JSON200.Results {
				where := ""
				if r.Page != nil {
					where = fmt.Sprintf(", page %d", *r.Page)
				} else if r.Row != nil {
					where = fmt.Sprintf(", row %d", *r.Row)
				}
				fmt.Fprintf(opts.Stdout, "%d. %s%s\n%s\n\n", i+1, r.DocumentName, where, r.Text)
			}
			return nil
		},
	}
	cmd.Flags().IntVar(&limit, "limit", 5, "Search hits to read (1..10); code pieces come first, nearby text on top")
	return cmd
}

type knowledgeTagFlags struct {
	brands         []string
	serialIDs      []string
	clearBrands    bool
	clearSerialIDs bool
}

func newKnowledgeTagCmd(opts *Options) *cobra.Command {
	f := &knowledgeTagFlags{}
	cmd := &cobra.Command{
		Use:   "tag <id>",
		Short: "Set a document's brands or serial IDs",
		Long: `Set every brand or every serial ID of a document. The list you give
replaces the current one; the other type stays. After that, Hail leaves
that type on this document as you set it. Needs a workspace owner or admin.

Example:
  hail knowledge tag <id> --brand "Northgate Solar"
  hail knowledge tag <id> --serial-id NX-3600 --serial-id NX-5000
  hail knowledge tag <id> --clear-serial-ids`,
		Args: argsOrHelp(1, "<id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			return runKnowledgeTag(cmd, opts, f, args[0])
		},
	}
	cmd.Flags().StringArrayVar(&f.brands, "brand", nil, "A brand; repeat for several")
	cmd.Flags().StringArrayVar(&f.serialIDs, "serial-id", nil, "A serial ID (model or product code); repeat for several")
	cmd.Flags().BoolVar(&f.clearBrands, "clear-brands", false, "Remove every brand")
	cmd.Flags().BoolVar(&f.clearSerialIDs, "clear-serial-ids", false, "Remove every serial ID")
	cmd.MarkFlagsMutuallyExclusive("brand", "clear-brands")
	cmd.MarkFlagsMutuallyExclusive("serial-id", "clear-serial-ids")
	return cmd
}

func runKnowledgeTag(cmd *cobra.Command, opts *Options, f *knowledgeTagFlags, rawID string) error {
	id, err := uuid.Parse(rawID)
	if err != nil {
		return fmt.Errorf("document id must be a UUID: %w", err)
	}
	type change struct {
		kind   client.KnowledgeDocumentTagUpdateType
		values []string
	}
	var changes []change
	if len(f.brands) > 0 || f.clearBrands {
		changes = append(changes, change{client.KnowledgeDocumentTagUpdateTypeBrand, append([]string{}, f.brands...)})
	}
	if len(f.serialIDs) > 0 || f.clearSerialIDs {
		changes = append(changes, change{client.KnowledgeDocumentTagUpdateTypeSerialId, append([]string{}, f.serialIDs...)})
	}
	if len(changes) == 0 {
		return fmt.Errorf("pass --brand, --serial-id, --clear-brands or --clear-serial-ids")
	}
	// Checked before any request, so a bad value never leaves one type
	// saved and the other not.
	for _, c := range changes {
		if len(c.values) > maxTagValues {
			return fmt.Errorf("%d %s in one command; send up to %d", len(c.values), tagTypeLabel(c.kind), maxTagValues)
		}
		for _, v := range c.values {
			if err := checkTagValue(c.kind, v); err != nil {
				return err
			}
		}
	}
	apiClient, err := opts.newClient()
	if err != nil {
		return err
	}
	var doc *client.KnowledgeDocumentResponse
	var saved []string
	for _, c := range changes {
		values := c.values
		resp, err := apiClient.UpdateKnowledgeDocumentTagWithResponse(cmd.Context(), openapi_types.UUID(id),
			&client.UpdateKnowledgeDocumentTagParams{}, client.KnowledgeDocumentTagUpdate{Type: c.kind, Values: &values})
		if err == nil && (resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil) {
			err = apiError(resp.HTTPResponse.StatusCode, resp.Body)
		} else if err != nil {
			err = fmt.Errorf("knowledge API: %w", err)
		}
		if err != nil {
			if len(saved) > 0 {
				// A type is saved already: say so, so nobody thinks nothing
				// changed. With --json, one object a script can read.
				if opts.JSON {
					_ = printJSON(opts.Stdout, map[string]any{
						"saved":     saved,
						"not_saved": []string{string(c.kind)},
						"document":  doc,
					})
				}
				return fmt.Errorf("%s saved; %s not saved: %w", tagTypeLabel(changes[0].kind), tagTypeLabel(c.kind), err)
			}
			return err
		}
		doc = resp.JSON200
		saved = append(saved, string(c.kind))
	}
	if err := printKnowledgeDocument(opts, doc, "tagged"); err != nil {
		return err
	}
	// A cleared type has no rows to show: say it stays empty.
	if !opts.JSON {
		if f.clearBrands {
			fmt.Fprintln(opts.Stdout, "  Brands:     none (set by your team)")
		}
		if f.clearSerialIDs {
			fmt.Fprintln(opts.Stdout, "  Serial IDs: none (set by your team)")
		}
	}
	return nil
}

func newKnowledgeFindTagsCmd(opts *Options) *cobra.Command {
	return &cobra.Command{
		Use:   "find-tags <id>",
		Short: "Find tags in the whole file",
		Long: `Hail reads every part of a ready document, not only its start, and
replaces its automatic tags with what it finds. For very large files, such
as spreadsheets with codes all the way to the end. Types you set with
'hail knowledge tag' stay. Hail reads in the background. Needs a workspace
owner or admin.

Example:
  hail knowledge find-tags <id>
  hail knowledge get <id>`,
		Args: argsOrHelp(1, "<id>"),
		RunE: func(cmd *cobra.Command, args []string) error {
			id, err := uuid.Parse(args[0])
			if err != nil {
				return fmt.Errorf("document id must be a UUID: %w", err)
			}
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			resp, err := apiClient.FindKnowledgeDocumentTagsWithResponse(
				cmd.Context(), openapi_types.UUID(id), &client.FindKnowledgeDocumentTagsParams{})
			if err != nil {
				return fmt.Errorf("knowledge API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusAccepted || resp.JSON202 == nil {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			if opts.JSON {
				return printJSON(opts.Stdout, resp.JSON202)
			}
			fmt.Fprintf(opts.Stdout, "✓ Hail is reading %d part(s) of the file.\n", resp.JSON202.Parts)
			fmt.Fprintf(opts.Stdout, "  Check:      hail knowledge get %s\n", id)
			return nil
		},
	}
}

// checkTagValue mirrors the API's value check (core/hailhq/core/knowledge/tags.py):
// printable and not blank, up to 255 characters; a serial ID up to 64,
// with at least one letter, mark or number. The server's check is final
// (it also applies NFKC to serial IDs); this one only stops a bad value
// before a request.
func checkTagValue(kind client.KnowledgeDocumentTagUpdateType, value string) error {
	if n := utf8.RuneCountInString(value); n > 255 {
		return fmt.Errorf("a tag value has %d characters; a value has up to 255", n)
	}
	v := strings.Join(strings.Fields(value), " ")
	if v == "" {
		return fmt.Errorf("a tag value cannot be blank")
	}
	for _, r := range v {
		if !unicode.IsPrint(r) {
			return fmt.Errorf("tag value %q has a character that cannot be shown", value)
		}
	}
	n := utf8.RuneCountInString(v)
	if kind == client.KnowledgeDocumentTagUpdateTypeSerialId {
		if n > 64 {
			return fmt.Errorf("serial ID %q has %d characters; a serial ID has up to 64", value, n)
		}
		if !strings.ContainsFunc(v, func(r rune) bool { return unicode.In(r, unicode.L, unicode.M, unicode.N) }) {
			return fmt.Errorf("serial ID %q needs at least one letter or digit", value)
		}
	}
	return nil
}

// maxTagValues is the API's request size guard for one type's list
// (MAX_TAG_VALUES_PER_REQUEST in core/hailhq/core/knowledge/tags.py).
const maxTagValues = 20000

func tagTypeLabel(kind client.KnowledgeDocumentTagUpdateType) string {
	if kind == client.KnowledgeDocumentTagUpdateTypeBrand {
		return "brands"
	}
	return "serial IDs"
}

// knowledgeTagLine is one tag type of a document for printing: its values,
// then who set them.
func knowledgeTagLine(d *client.KnowledgeDocumentResponse, kind string) string {
	if d.Tags == nil {
		return ""
	}
	var values []string
	auto, manual := false, false
	for _, t := range *d.Tags {
		if t.Type != kind {
			continue
		}
		values = append(values, t.Value)
		switch t.Source {
		case client.KnowledgeDocumentTagResponseSourceAuto:
			auto = true
		case client.KnowledgeDocumentTagResponseSourceManual:
			manual = true
		}
	}
	if len(values) == 0 {
		return ""
	}
	// An older Hail sends no source: no label then.
	line := strings.Join(values, ", ")
	if manual {
		line += " (set by your team)"
	} else if auto {
		line += " (found by Hail)"
	}
	return line
}

func printKnowledgeDocument(opts *Options, d *client.KnowledgeDocumentResponse, verb string) error {
	if opts.JSON {
		return printJSON(opts.Stdout, d)
	}
	if verb != "" {
		fmt.Fprintf(opts.Stdout, "✓ Document %s: %s\n", verb, d.Id.String())
	} else {
		fmt.Fprintf(opts.Stdout, "Document %s\n", d.Id.String())
	}
	fmt.Fprintf(opts.Stdout, "  Name:       %s\n", d.Name)
	fmt.Fprintf(opts.Stdout, "  Status:     %s\n", d.Status)
	fmt.Fprintf(opts.Stdout, "  Pieces:     %d\n", d.PieceCount)
	if d.Error != nil {
		fmt.Fprintf(opts.Stdout, "  Error:      %s\n", *d.Error)
	}
	if line := knowledgeTagLine(d, "brand"); line != "" {
		fmt.Fprintf(opts.Stdout, "  Brands:     %s\n", line)
	}
	if line := knowledgeTagLine(d, "serial_id"); line != "" {
		fmt.Fprintf(opts.Stdout, "  Serial IDs: %s\n", line)
	}
	if d.Status == client.KnowledgeDocumentResponseStatusPending || d.Status == client.KnowledgeDocumentResponseStatusProcessing {
		fmt.Fprintf(opts.Stdout, "  Check:      hail knowledge get %s\n", d.Id.String())
	}
	return nil
}
