# OpenClaw Session Log — 2026-04-04 (Night Session)

## Summary

Full-stack debugging and deployment session that brought both the **main** (Julio) and **carlos** (Thinkpad) agents from broken to fully operational, plus infrastructure hardening.

## What Was Broken

1. **Empty responses from the main agent** — the TUI showed `[]` and `TOKENS: n/a` for every message
2. **Carlos remote agent not working** — no node host, no SSH tunnel, no exec capability on the Thinkpad
3. **Bloated bootstrap files** — AGENTS.md at 7809 chars eating context budget, causing model confusion
4. **Poisoned session history** — old exec denial messages baked into Carlos's session, causing the model to repeat "requires approval" instead of calling tools

## Fixes Applied

### 1. SSE Streaming Fix (commit `3edafbc`)

**Root cause:** When OpenClaw sends `stream: true`, the proxy converted it to `stream: false` to intercept tool calls, but returned the response as raw JSON. OpenClaw expected SSE format (`text/event-stream` with `data:` lines) and silently dropped the response.

**Fix:** Added `non_streaming_to_sse()` function in `toolcall_proxy.py` that wraps the transformed response back into proper SSE format before returning it to OpenClaw.

### 2. Carlos Remote Agent via SSH Tunnel (commit `2ea1b20`)

**Architecture:**

```
julio (10.42.0.1)                    Thinkpad (10.42.0.235)
┌──────────────┐                     ┌──────────────────────┐
│  Gateway     │◄────SSH tunnel──────│  openclaw-tunnel.svc │
│  :18789      │     (encrypted)     │  :18790 → :18789     │
│  (loopback)  │                     │                      │
│              │◄────WebSocket───────│  openclaw-node.svc   │
│              │     (via tunnel)    │  "thinkpad"          │
└──────────────┘                     └──────────────────────┘
```

- Gateway stays bound to loopback — no ports exposed on the network
- SSH tunnel encrypts all traffic between machines
- Two systemd services on the Thinkpad: `openclaw-tunnel.service` and `openclaw-node.service`
- Node host paired and connected with `system.run` capability

### 3. Exec Approvals Fix (on Thinkpad)

**Root cause:** The node host's `exec-approvals.json` had no `defaults` section, so it fell back to the internal deny policy even though the gateway config said `security: full`.

**Fix:** Set `"defaults": {"security": "full", "ask": "off"}` in `/root/.openclaw/exec-approvals.json` on the Thinkpad.

### 4. Bootstrap Cleanup (commit `49e3d43` + manual)

**Root cause:** Two separate Carlos workspaces existed:
- `/home/julio/openclaw/agents/carlos/` (repo, clean)
- `/home/julio/agents/carlos/` (standalone, bloated 7809-char AGENTS.md)

The gateway used the standalone one. The bloated AGENTS.md was a generic template full of irrelevant instructions about memory management, group chats, etc.

**Fix:** Replaced with a minimal AGENTS.md focused on tool usage rules.

### 5. Session History Poisoning

**Root cause:** Early exec attempts were denied by the node (before approvals were fixed). These denial messages and the model's "requires approval" responses were stored in the session. The model kept seeing its own failed attempts and repeating the pattern.

**Fix:** `/session new` in the TUI to start a clean session.

### 6. Daily Health Check (commits `95a38ef`, `700e828`)

Created `scripts/healthcheck.sh` that checks:

| Check | What it verifies |
|-------|-----------------|
| Proxy service | `openclaw-proxy.service` is active |
| Proxy HTTP | `http://127.0.0.1:5001/health` responds |
| Gateway | Process running + health endpoint |
| Carlos SSH tunnel | `openclaw-tunnel.service` on Thinkpad via SSH |
| Carlos node host | `openclaw-node.service` on Thinkpad + gateway connectivity |
| Model endpoint | Test prompt through full proxy → Featherless stack |
| System resources | Memory and disk usage at 80%/90% thresholds |

Cron job set: daily at 08:00 EEST, logging to `/tmp/openclaw/healthcheck.log`.

## Current State

| Component | Status |
|-----------|--------|
| Proxy service | Running (systemd) |
| Gateway | Running |
| Main agent (Julio) | Working — tool calls + responses |
| Carlos agent (Thinkpad) | Working — remote exec via SSH tunnel |
| Carlos node | Paired + connected |
| Health check cron | Active (daily 08:00) |
| Disk usage | 97% — needs attention |

## Files Changed

| File | Purpose |
|------|---------|
| `toolcall_proxy.py` | SSE conversion, request logging, tool call interception |
| `openclaw.json` | Carlos agent config with `exec.host=node` |
| `agents/carlos/IDENTITY.md` | Carlos RF assessment identity |
| `scripts/setup-carlos-node.sh` | Thinkpad node host deployment script |
| `scripts/healthcheck.sh` | Daily health check for full stack |

## Known Issues

1. **Disk at 97%** — needs cleanup on julio's machine
2. **AGENTS.md at `/home/julio/agents/carlos/`** — the standalone workspace is the one the gateway uses, not the repo copy
3. **Debug logging** — `PROXY_DUMP_REQUEST` env var support is still in the proxy; remove for production if desired
