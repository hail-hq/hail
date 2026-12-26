---
target: "mcp.so"
slug: mcp-so
category: mcp-registry
url: "https://mcp.so/submit"
score: 6.5
status: submitted
---

# mcp.so

## TODO

- [x] Checked 2026-11-16: Hail is not listed (search "hail" on mcp.so; no GitHub issue for hail-hq in chatmcp/mcpso)
- [x] Submitted as a GitHub issue (free route): <https://github.com/chatmcp/mcpso/issues/7604>, 2026-11-18
- [ ] Confirmed live: record the listing URL in **Notes**

## Steps to submit

The web form at <https://mcp.so/submit> now charges a one-time $39 fee ("Publish immediately without review"). The free route is a GitHub issue in `chatmcp/mcpso`. Other remote servers use the title "Submit Remote MCP Server: <Name> (<registry name>)".

1. Save the issue body from **Content** below to a file, for example `mcpso-issue.md`.
2. Open the issue from the folder that holds that file, signed in to the `gh` CLI:

```bash
gh issue create \
  --repo chatmcp/mcpso \
  --title "Submit Remote MCP Server: Hail (io.github.hail-hq/hail-mcp)" \
  --body-file mcpso-issue.md
```

3. Record the issue URL in **Notes**. Check <https://mcp.so/search?q=hail> for the listing later.

## Content

Issue body:

````markdown
### Server Name

Hail

### Category

Communication

### Official Website / Documentation

https://hail.so/docs/mcp

### Repository

https://github.com/hail-hq/hail (open source, AGPLv3). The MCP server is in the `mcp/` folder. The hosted server needs no local install.

### Remote MCP Endpoint

`https://mcp.hail.so`, Streamable HTTP. OAuth 2.1 with dynamic client registration; sign in with a Hail account.

### Remote MCP Config

```json
{
  "mcpServers": {
    "hail": {
      "type": "http",
      "url": "https://mcp.hail.so"
    }
  }
}
```

### Description

Get an AI agent that answers calls, texts, and email. Make people glad they reached out.

Run an AI receptionist or answering service for your business, support for your customers, outbound calls for sales, or a personal assistant. Your agent handles calls, texts, and email day and night, books appointments in your calendar, and passes a call to you or your team when a person is needed.

Get a number in 120+ countries, or port your number, and send and answer email from your own domain.

Your agent opens tickets in your help desk, and every call, text, and email reaches your app by webhook.

Set it all up by chat from any MCP client, like Claude, ChatGPT, or Cursor, or build your own agent with the API. Hail is open source.

Listed in the official MCP registry as `io.github.hail-hq/hail-mcp`.
````

## Notes

- 2026-11-18: submitted as <https://github.com/chatmcp/mcpso/issues/7604>. The description is the long listing copy from `README.md`.

- 2026-11-16: the old two-field form (name, GitHub URL) from 2026-07 is gone. The page now has tabs (MCP Server, Remote Server, MCP Client, AI Product) and the $39 paid option.
- No review time is stated. The repo had about 4,500 open issues on 2026-11-16.
