# Implementation Batch 2026-12-22

## Follow-on batch: provider event streaming, worker recovery, and session parity

### Implemented in the current PR branch

- MCP sessions now own independent bounded SSE event buffers and event ID cursors (512 events per session).
- SSE publication requires a currently valid bearer token and an active MCP session; replay is isolated by session.
- Open SSE streams terminate after token revocation or session deletion.
- MCP `tools/call` with the standard `_meta.progressToken` publishes progress and terminal notifications while retaining the ordinary invoke/result behavior.
- Native provider streaming is an explicit opt-in via `_meta.portable-cli-mcp.stream: true`; SessionEventBridge persists each provider event before publishing `notifications/message` and `notifications/progress`.
- Duplicate stream requests do not republish historical events.
- SSE observer failures do not abort an active provider operation.
- Worker IPC failures now transition the run to UNKNOWN rather than FAILED when the remote outcome may be uncertain.
- MCP `notifications/cancelled` is correlated with active tools/call requests by session and JSON-RPC request ID. The provider is asked to cancel first; only confirmed cancellation becomes CANCELLED, while ambiguous cancellation becomes UNKNOWN.
- Provider Workers have a bounded three-restart budget. Runtime observes the new WorkerIdentity, drains/removes the previous proxy, marks interrupted provider runs UNKNOWN, and attaches a new generation-pinned proxy without replay.
- Added tests for gateway streaming, normal progress semantics, per-session SSE isolation, HTTP progress delivery, Worker IPC UNKNOWN outcomes, and generation-pinned reattachment.

### Provider session parity and regression repair

- Fixed the provider-stream branch indentation regression in `MCPGatewayService.call_tool`; explicit stream mode now reaches `SessionEventBridge.stream` while standard progress metadata retains invoke/result behavior.
- Added Claude SDK public helper operations for session list, metadata, transcript messages, fork, delete, rename, tag, subagent list, and subagent transcript. Synchronous helpers run off the event loop.
- Antigravity ACP now records negotiated agent capabilities and gates session list/load/fork/resume/close on the advertised v1 capabilities. ACP server requests no longer pollute the session notification queue.
- Added fake SDK and ACP process tests for the above paths.

### Explicitly not complete

- Raw HTTP GET observer disconnect is not treated as a cancellation request. MCP `notifications/cancelled` is implemented; cancellation remains UNKNOWN unless the native adapter confirms it.
- Official MCP Streamable HTTP conformance suite and full hostile-input coverage remain pending.
- Windows Job Objects, live authenticated Claude/Antigravity provider tests, and complete feature parity remain pending.
- Current CI for the latest branch head must complete before this batch is considered validated.

## Historical initial implementation batch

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

CI matrix is Ubuntu / Windows × Python 3.11 / 3.12 / 3.13. macOS is explicitly unsupported and excluded from CI. The result for the final commit must be checked before this batch is considered validated.
