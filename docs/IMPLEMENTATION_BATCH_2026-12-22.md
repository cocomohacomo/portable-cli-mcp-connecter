# Implementation Batch 2026-12-22

## Scope completed in this batch

This batch advances the second implementation stage from a registry-only contract to a durable execution boundary.

### Capability registry and persistence

- SQLite schema v2 adds capability manifest history.
- Schema v1 databases are migrated in place.
- Manifest fingerprints exclude probe timestamps, so unchanged probes do not create duplicate versions.
- Added/removed/modified capability IDs and provider/adapter version changes are audited.
- Restored manifests are downgraded to UNKNOWN until a fresh live probe is performed.
- SQLite WAL activation is verified; initialization fails if WAL is unavailable.

### Adapter host and durable session bridge

- AdapterHost persists fresh manifests before exposing capabilities.
- Per-provider concurrency is bounded.
- Invocation and stream timeouts are enforced.
- Shutdown waits for in-flight operations before closing adapters.
- A queued request cancelled before obtaining an execution slot is prevented from starting later.
- SessionEventBridge persists run admission, provider events, and results.
- Duplicate request IDs are not executed again.
- Timeout, cancellation, consumer disconnect, and uncertain provider outcomes are recorded as UNKNOWN.
- Concurrent cancellation/completion races preserve terminal outcomes; a late provider result cannot overwrite a confirmed cancellation.
- Completion/cancellation races are reconciled so a confirmed cancellation is not overwritten by a late provider result.

### MCP gateway service layer

- Tool inventory is derived from live, verified capabilities.
- Only AVAILABLE capabilities are published.
- Tool listing and invocation require capability-specific authorization scopes.
- Provider input JSON Schema is checked before dispatch.
- The service is transport-neutral. No HTTP listener or Streamable HTTP MCP endpoint is claimed.

### Provider detection

- Added a non-interactive Claude Code version / SDK package probe.
- Added an Antigravity CLI version / ACP help probe.
- Added a probe command that persists the detected inventory and history.
- All discovered features remain UNKNOWN until a live provider handshake and behavioral verification succeeds. CLI presence or help output is not treated as proof of feature support.

## Important boundaries

This batch does NOT implement or claim:

- Claude Agent SDK execution adapter.
- Antigravity ACP protocol client.
- MCP Streamable HTTP server.
- Token broker, durable token vault, token rotation/revocation, or approval UI.
- Gateway-to-adapter process IPC.
- Provider-specific session list/resume/fork, hooks, tool-call permission routing, file diffs, terminal streaming, and elicitation.
- Physical USB removal, power-loss, or filesystem compatibility certification.

These remain explicit next tasks. In particular, the gateway service is not yet safe to expose through a tunnel because the transport-level bearer-token verifier and token broker are not implemented.

## Local verification

Run:

    python -m pip install -e .
    python -m unittest discover -s tests -v
    portable-cli-mcp --root ./portable-runtime init
    portable-cli-mcp --root ./portable-runtime probe

CI matrix remains Ubuntu / Windows / macOS × Python 3.11 / 3.12 / 3.13. The result for the final commit must be checked before this batch is considered validated.
