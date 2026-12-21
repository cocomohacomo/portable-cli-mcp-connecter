# Durable Bridge and MCP Gateway Service v0.1

## Implemented

### Capability history

StateStore schema v2 adds a versioned capability manifest history. Each snapshot is sanitized before persistence and stored with a stable fingerprint that excludes the probe timestamp. Repeated identical probes do not create duplicate history entries. New snapshots include a diff of added, removed, and modified capabilities and provider/adapter version changes.

Existing schema v1 databases are upgraded in place. No run/event rows are rewritten. The latest manifest can be inspected through the store API.

Persisted manifests are restored as stale at runtime: every capability is downgraded to unknown until a fresh adapter probe completes. This is deliberate; a previous machine's or previous binary's available status is not proof of current support.

### Session/Event Bridge

SessionEventBridge integrates AdapterHost with the durable SQLite ledger:

- Admission is persisted before invoking a provider.
- Request identity includes provider, operation, payload, session, deadline, and idempotency key.
- Duplicate request IDs return the existing run and are never executed a second time.
- Adapter results and stream events are persisted before being returned to the caller.
- Provider event IDs and provider sequence numbers are retained in event payloads; the store assigns its own monotonic durable sequence.
- Provider exceptions are recorded by exception class only, not raw exception text.
- Ambiguous cancellation is marked unknown; the bridge does not claim cancellation succeeded.
- Cancellation of a terminal run is a no-op.

The bridge intentionally does not claim exactly-once execution. A lost response after a provider accepted work remains an uncertainty that requires provider-specific reconciliation.

### MCP Gateway service layer

MCPGatewayService builds a tool catalog from the live registry and invokes only available capabilities. It applies a mandatory authorizer callback and capability-specific scopes. Unknown/partial capabilities are not published as tools.

This module is a transport-neutral service layer, not yet an HTTP MCP server. It is designed to be mounted on the official MCP Python SDK Streamable HTTP transport after token verification, lifecycle and protocol integration tests are complete. It does not create a public listener or assume a tunnel URL is authentication.

## Not yet implemented / not claimed

- Actual Streamable HTTP MCP protocol server and MCP SDK lifecycle.
- Token broker, secure token storage, rotation, revocation and approval UI.
- Claude Agent SDK adapter and Antigravity ACP client.
- Cross-process IPC between Gateway, adapters and Guardian/Supervisor.
- Provider-specific session list/resume/fork, native permission requests, file diffs, terminal I/O, elicitation and hooks.
- Hardware USB filesystem removal/power-loss tests.

## Validation strategy

Unit tests cover schema persistence, stable fingerprints, capability diffing, stale restoration, duplicate request admission, result/event durability, cancellation ambiguity and scope-based gateway admission. The CI matrix remains the authoritative cross-platform validation. Real provider behavior requires an installed, authenticated CLI and cannot be certified by mocks alone.
