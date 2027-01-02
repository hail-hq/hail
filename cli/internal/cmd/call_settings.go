package cmd

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"strconv"

	"github.com/spf13/cobra"

	"github.com/hail-hq/hail/cli/internal/client"
)

// newCallSettingsCmd builds `hail call settings`: show the workspace's call
// settings, and `set` to change them (GET and PATCH /v1/call-settings).
func newCallSettingsCmd(opts *Options) *cobra.Command {
	cmd := &cobra.Command{
		Use:   "settings",
		Short: "Show the workspace's call settings (an agent's own settings win)",
		Args:  argsOrHelp(0, ""),
		RunE: func(cmd *cobra.Command, args []string) error {
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			resp, err := apiClient.GetCallSettingsWithResponse(cmd.Context(), &client.GetCallSettingsParams{})
			if err != nil {
				return fmt.Errorf("call settings API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			return printCallSettings(opts, resp.JSON200)
		},
	}
	cmd.AddCommand(newCallSettingsSetCmd(opts))
	return cmd
}

func newCallSettingsSetCmd(opts *Options) *cobra.Command {
	var (
		follow, recording, transcript bool
		recordingDays                 int
		transcriptDays                string
		maxMinutes                    int
		aiLine                        string
	)
	cmd := &cobra.Command{
		Use:   "set",
		Short: "Change the workspace's call settings (only the flags you pass change)",
		Args:  argsOrHelp(0, ""),
		RunE: func(cmd *cobra.Command, args []string) error {
			changed := cmd.Flags().Changed
			body := map[string]any{}
			if changed("follow-caller-language") {
				body["follow_caller_language"] = follow
			}
			if changed("recording") {
				body["recording_enabled"] = recording
			}
			if changed("recording-days") {
				body["recording_retention_days"] = recordingDays
			}
			if changed("transcript") {
				body["transcript_enabled"] = transcript
			}
			if changed("transcript-days") {
				if transcriptDays == "keep" {
					body["transcript_retention_days"] = nil // null: kept while the account is open
				} else {
					days, err := strconv.Atoi(transcriptDays)
					if err != nil {
						return fmt.Errorf("--transcript-days takes 7, 30, 365 or keep")
					}
					body["transcript_retention_days"] = days
				}
			}
			if changed("max-minutes") {
				if maxMinutes == 0 {
					body["max_duration_seconds"] = nil // null: the default limit
				} else {
					body["max_duration_seconds"] = maxMinutes * 60
				}
			}
			if changed("ai-line") {
				body["ai_disclosure_line"] = aiLine
			}
			if len(body) == 0 {
				return fmt.Errorf("nothing to change: pass at least one flag")
			}
			apiClient, err := opts.newClient()
			if err != nil {
				return err
			}
			raw, _ := json.Marshal(body)
			resp, err := apiClient.UpdateCallSettingsWithBodyWithResponse(
				cmd.Context(), &client.UpdateCallSettingsParams{}, "application/json", bytes.NewReader(raw))
			if err != nil {
				return fmt.Errorf("call settings API: %w", err)
			}
			if resp.HTTPResponse.StatusCode != http.StatusOK || resp.JSON200 == nil {
				return apiError(resp.HTTPResponse.StatusCode, resp.Body)
			}
			return printCallSettings(opts, resp.JSON200)
		},
	}
	cmd.Flags().BoolVar(&follow, "follow-caller-language", false, "Calls without an agent answer in the caller's language when they switch to another one the call can hear and speak, see hail.so/docs/languages (off by default: a call changes language when the person asks); --follow-caller-language=false turns it off")
	cmd.Flags().BoolVar(&recording, "recording", false, "Record the workspace's calls with --recording, or not with --recording=false. Recording is included in the call price")
	cmd.Flags().IntVar(&recordingDays, "recording-days", 30, "Days a recording is kept: 7, 30 or 365")
	cmd.Flags().BoolVar(&transcript, "transcript", true, "Keep the transcript and summary of the workspace's calls with --transcript, or clear them when each call ends, after the summary was sent, with --transcript=false")
	cmd.Flags().StringVar(&transcriptDays, "transcript-days", "keep", "Days a transcript and summary are kept: 7, 30 or 365; keep holds them while the account is open")
	cmd.Flags().IntVar(&maxMinutes, "max-minutes", 0, "Soft cap per call, 1..60 minutes, for agents without their own limit (0 = the default)")
	cmd.Flags().StringVar(&aiLine, "ai-line", "", "Workspace AI line; {org} is your organization's name. It must tell the person they are talking to an AI ('' = the built-in line)")
	return cmd
}

func printCallSettings(opts *Options, s *client.CallSettingsResponse) error {
	if opts.JSON {
		return printJSON(opts.Stdout, s)
	}
	limit := fmt.Sprintf("%d min (default)", s.DefaultMaxDurationSeconds/60)
	if s.MaxDurationSeconds != nil {
		limit = fmt.Sprintf("%d min", *s.MaxDurationSeconds/60)
	}
	line := "(built-in)"
	if s.AiDisclosureLine != nil {
		line = *s.AiDisclosureLine
	}
	recording := yesNo(s.RecordingEnabled)
	if !s.RecordingAvailable {
		recording = "no (turned off on this server)"
	}
	transcripts := "yes, kept while the account is open"
	if s.TranscriptRetentionDays != nil {
		transcripts = fmt.Sprintf("yes, kept %d days", *s.TranscriptRetentionDays)
	}
	if !s.TranscriptEnabled {
		transcripts = "no (cleared when the call ends)"
	}
	fmt.Fprintf(opts.Stdout, "Call settings\n")
	fmt.Fprintf(opts.Stdout, "  Follow caller: %s\n", yesNo(s.FollowCallerLanguage))
	fmt.Fprintf(opts.Stdout, "  Recording:     %s, kept %d days\n", recording, s.RecordingRetentionDays)
	fmt.Fprintf(opts.Stdout, "  Transcripts:   %s\n", transcripts)
	fmt.Fprintf(opts.Stdout, "  Max length:    %s\n", limit)
	fmt.Fprintf(opts.Stdout, "  AI line:       %s\n", line)
	return nil
}
