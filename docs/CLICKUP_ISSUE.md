# ClickUp custom MCP: tools never discovered

Status: open · Repro: confirmed against Modal-hosted Streamable HTTP MCP · Date: 2026-08-11

This document is written so it can be shared with **ClickUp Support** or posted for the community. It describes a concrete bottleneck when connecting a custom remote MCP server to ClickUp.

## Summary

ClickUp successfully authenticates and completes part of the MCP Streamable HTTP handshake against a public HTTPS MCP server, but **never issues `tools/list`**. As a result the App Center UI stays on “connected / couldn’t load tools” (or equivalent) and **no tools appear under AI Tools**.

The same server works in **Cursor** (remote Streamable HTTP) and via **curl** / FastMCP clients: `initialize` → `tools/list` → `tools/call` all succeed.

## Environment

| Piece | Detail |
|------|--------|
| Client | ClickUp browser App Center → **MCP Servers** → **Add Custom MCP Server** |
| Transport | Streamable HTTP (`POST`/`GET` on a single `/mcp` URL) |
| Server | FastMCP `2.14.5` on [Modal](https://modal.com) (`stateless_http=True`, `json_response=True`) |
| Auth | API key via `Authorization` header (raw key or `Bearer`); also accepts `x-api-key` |
| Docs followed | [Connect an MCP server to your Workspace](https://help.clickup.com/hc/en-us/articles/38503227973655-Connect-an-MCP-server-to-your-Workspace) |

## Observed ClickUp request sequence

From server access logs (ClickUp traffic identified by `User-Agent: node` + Datadog trace headers):

1. `POST /mcp` · `method: initialize` → **200** + `mcp-session-id`
2. `POST /mcp` · `method: notifications/initialized` → **202**
3. `GET /mcp` · `Accept: text/event-stream` (+ session id) → **200** SSE stream opens
4. `POST /mcp` · `method: ping` (protocol ping, not a tool) → **200** `{"result":{}}`
5. ClickUp **retries** the whole handshake (new `initialize` / new session)
6. Again ends on protocol **`ping`**

**Missing:** `tools/list` (and therefore no tool schemas, no AI Tools entries).

Auth is not the failure mode: `auth_match=yes`, HTTP 200/202 throughout.

### What a working client does (Cursor / curl)

1. `initialize` → 200  
2. `notifications/initialized` → 202  
3. `tools/list` → 200 with tools (`ping`, `get_account_summaries`, `run_report`, …)  
4. `tools/call` as needed  

## Bottleneck (hypothesis)

ClickUp’s custom-MCP validator appears to treat **protocol `ping` after SSE** as sufficient for “connection health”, but **tool discovery (`tools/list`) is never performed** on this Streamable HTTP path.

Contributing factors we hit while debugging (server-side workarounds applied; ClickUp still did not call `tools/list`):

| Issue | Symptom | Mitigation on our server |
|------|---------|---------------------------|
| Trailing-slash redirect | Slash mismatch with FastMCP path caused **307** loops for some clients | Normalize `/mcp/` → `/mcp` (FastMCP 2.14+ serves `/mcp`) |
| `Accept: application/json` only | MCP transport returned **406** | Normalize POST Accept to `application/json`; keep SSE on GET |
| Stateless FastMCP has no session id | ClickUp sends/stores `mcp-session-id` | Mint/echo synthetic `mcp-session-id` on responses; strip inbound id before FastMCP (stateless) |
| `BaseHTTPMiddleware` + SSE | Long-lived GET SSE **wedged** the Modal container | Pure ASGI auth middleware |
| Stateful sessions on Modal | In-memory sessions + SSE + single container still hung / scaled poorly | Stay **stateless** (Modal-recommended) |
| `listChanged` nudge | Injected SSE `notifications/tools/list_changed` after GET | ClickUp still only `ping`’d — did **not** follow up with `tools/list` |

**Core gap:** even with a healthy handshake and a working `tools/list` endpoint, ClickUp’s client never requests tools.

## What we need from ClickUp / community

1. Confirm whether custom MCP servers on Streamable HTTP are supposed to call **`tools/list`** during App Center connect (docs say tools should appear after a valid connection).
2. If yes, fix the client so it calls `tools/list` after `initialized` (and/or after protocol `ping`), same as Cursor and the MCP inspector.
3. If ClickUp requires **stateful** sessions (GET SSE bound to the same in-memory session as `initialize`), document that clearly — pure serverless hosts (Modal, Cloud Run scale-to-zero) cannot keep sticky session state without extra infrastructure (Redis, single long-lived replica, etc.).
4. Publish a minimal public reference custom MCP URL + expected wire log for a successful “tools loaded” connect.

## Minimal reproduction (any Streamable HTTP MCP)

Server requirements:

- Public `https://…/mcp` (slash optional if server rewrites)
- API key auth
- At least one tool
- Responds to `initialize`, `notifications/initialized`, protocol `ping`, and `tools/list`

Connect in ClickUp App Center with Authorization header = API key.  
Watch server logs: if you only see `initialize` → `initialized` → GET SSE → `ping` (loop) and **no** `tools/list`, this is the same bottleneck.

### curl proof that tools exist

```bash
URL="https://YOUR_WORKSPACE--analytics-mcp-ga-web.modal.run/mcp"
KEY="YOUR_MCP_API_KEY"

curl -s -D /tmp/mcp.hdr -o /tmp/mcp.init -X POST "$URL" \
  -H "Authorization: $KEY" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"repro","version":"0"}}}'

SID=$(awk 'BEGIN{IGNORECASE=1} /^mcp-session-id:/{print $2}' /tmp/mcp.hdr | tr -d '\r')

curl -s -X POST "$URL" \
  -H "Authorization: $KEY" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json" \
  -H "mcp-session-id: $SID" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'
```

A healthy server returns tool names in the JSON body. ClickUp never sends this `tools/list` request during App Center connect.

## Related repo

This repository hosts the Modal deployment used for the repro. Setup and Cursor config: see [README.md](../README.md).
