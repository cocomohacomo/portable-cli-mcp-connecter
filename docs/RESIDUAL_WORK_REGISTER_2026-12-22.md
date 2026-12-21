# Residual Work Register and Implementation Batch 2026-12-22

This register separates code that exists from integration and validation that
has not been completed. A protocol primitive is not evidence that a running
provider worker is connected or production-ready.

## Implemented in prior and current batches

- Added `worker_protocol.py`: versioned worker identity and message envelopes.
- Added generation fencing so a response from a replaced worker is rejected.
- Added duplicate terminal-response suppression and contiguous stream sequence
  validation.
- Added focused tests for round trips, stale generations, duplicate terminal
  messages, stream ordering, and unsupported message kinds.
- Added `worker_rpc.py`: authenticated RPC wrapper around a native adapter.
- Added a parent-side proxy for capability discovery, invoke, stream, cancel,
  health, and close.
- Stream events are delivered through bounded pull queues; idle polling is
  bounded so abandoned clients do not pin server handlers indefinitely.
- Added fake-provider integration tests for invoke, stream ordering, health,
  and cancellation.

The RPC service is now launched through a fixed worker entrypoint under
Guardian. Runtime accepts only the known provider IDs (`claude`, `antigravity`)
and a bounded options object, generates an ephemeral IPC secret in memory, and
passes startup data over the Guardian-to-worker stdin pipe. Secrets are not
placed in argv, environment variables, or the USB config file. Guardian waits
for the worker's bounded JSON readiness frame, drains subsequent worker stdout to
prevent pipe backpressure deadlocks, and reports the loopback port and worker
identity to Supervisor. Runtime pins the proxy to that identity and
registers it with AdapterHost. Antigravity worker permission requests share the
durable ApprovalBroker database and remain fail-closed when no approval exists.

This is process-boundary integration, not a claim of complete provider parity.
Configured workers start live provider adapters, but all discovered capability
entries remain UNKNOWN until operation-specific behavioral verification. Worker restart uses a bounded three-restart budget with exponential backoff.
Runtime observes each new readiness identity, drains and removes the old proxy,
marks only that provider's active ledger runs UNKNOWN, and attaches a new
identity-pinned proxy. It never replays an interrupted request. A generation is
attempted only once; failed attachment remains fail-closed until a new generation
is observed. Windows
process-tree cleanup remains best-effort pending Job Objects. A regression test
forces 2 MB of post-readiness stdout and verifies that the worker receives EOF
and exits without Guardian having to kill it.

## MCP Streamable HTTP SSE and provider event integration (implementation added; CI validation pending)

- POST negotiates JSON or a single-message SSE response through `Accept`.
- GET opens an authenticated SSE stream bound to the exact MCP session and bearer token.
- Each MCP session has an independent monotonically increasing event ID and 512-event replay window; another session cannot observe or evict its event history.
- `Last-Event-ID` resumes within that session; stale cursors receive HTTP 409 and future cursors HTTP 400.
- MCP `tools/call` with `_meta.progressToken` publishes terminal/progress notifications while preserving the standard invoke/result behavior. Explicit `_meta.portable-cli-mcp.stream: true` opts into the provider's native adapter stream, persists events through SessionEventBridge, and publishes `notifications/message` plus `notifications/progress` to that session's GET stream.
- A terminal run-state notification is published after stream completion. Historical duplicate runs are not re-published.
- SSE delivery failures do not interrupt an otherwise-running provider operation. Token revocation or MCP session deletion terminates an open SSE stream.
- MCP `notifications/cancelled` is correlated to active tools/call requests by session and JSON-RPC request ID. The gateway asks the native adapter to cancel first; confirmed cancellation becomes CANCELLED, while an unconfirmed/error acknowledgement becomes UNKNOWN. The local call task is then stopped without overwriting that terminal state.
- Current limitation: a raw HTTP disconnect is not itself interpreted as a cancellation notification. Official MCP conformance and cancellation fault-injection tests remain open.

## Residual work register

| Priority | Area | Remaining work | Acceptance evidence |
|---|---|---|---|
| P0 | Worker IPC | Connect Guardian startup handshake to authenticated IPC endpoint | Integration test starts a worker and verifies identity + secret |
| P0 | Worker IPC | Implement supervisor-side worker proxy for invoke, stream, cancel, health, shutdown | Contract tests against a fake worker |
| P0 | Worker IPC | Add request correlation, deadline propagation, backpressure, and bounded queues | Slow consumer and concurrent request tests |
| P0 | Worker IPC | Fence stale generations and reconcile worker death to UNKNOWN | Kill/restart fault-injection tests |
| P0 | Lifecycle | Ensure Guardian reaps the full process tree on all supported OSes | Windows Job Object + POSIX process-group tests |
| P0 | MCP | Complete MCP protocol conformance, response negotiation edge cases, and HTTP disconnect/cancellation fault injection | official protocol conformance suite + disconnect fault injection |
| P1 | Runtime | Register provider adapters from validated configuration | startup integration tests |
| P1 | Runtime | Probe live provider handshake and behavior before publishing AVAILABLE | negative and positive capability probes |
| P1 | Claude | Complete SDK session lifecycle, permissions, hooks, tools, MCP controls | SDK fake + authenticated live CLI tests |
| P1 | Antigravity | Complete ACP filesystem, terminal, elicitation, permission and cancellation mapping | ACP conformance fixture tests |
| P1 | Security | Bind ApprovalBroker to all provider permission requests and audit decisions | allow/deny/expiry/race tests |
| P1 | Security | Credential vault, rotation, revocation, backup and recovery | threat-model and recovery tests |
| P1 | Operations | Cross-process heartbeat, health and status registry | supervisor crash/restart tests |
| P2 | Remote | Tunnel provider abstraction with authenticated lifecycle | security integration tests; loopback remains default |
| P2 | Portability | USB filesystem, sudden removal, safe-eject and WAL compatibility | physical test matrix |
| P2 | Release | Packaging, upgrade, rollback and clean-machine install | release artifact smoke tests |

## Ordered implementation batches

### Batch A: Worker process boundary (implementation integrated; validation pending)

1. [done] Define validated worker launch configuration and ephemeral IPC secret handoff over stdin.
2. [done] Start the fixed provider worker under Guardian and verify its readiness handshake.
3. [done] Register the generation-pinned proxy with AdapterHost from Runtime configuration.
4. [done] Add worker-generation identity to every RPC request and response.
5. [done] Route invoke, stream, cancel, health and close through that proxy API.
6. [partial] Apply bounded stream leases, bounded concurrency, backpressure, and request correlation; end-to-end deadline propagation still needs launcher integration.
7. [done] Mark the affected provider's in-flight ledger runs UNKNOWN on worker death.
   Never automatically replay non-idempotent operations.
8. Add fault injection for abrupt exit, delayed response, duplicate response,
   stale generation, malformed frame, and consumer disconnect.

### Batch B: MCP streaming transport (partial implementation added)

1. [done] Negotiate JSON versus SSE responses for POST requests.
2. [done] Add authenticated GET SSE streams with bearer-scoped event IDs, bounded replay, and `Last-Event-ID` recovery.
3. [done] Reject stale replay cursors with HTTP 409 and enforce payload limits.
4. [partial] Add transport tests for replay, response negotiation, and replay-window expiry; CI has not yet validated them.
5. [done] Wire SessionEventBridge provider stream events to session-scoped SSE notifications when the MCP progress token is supplied.
6. [done] Isolate each session's event buffer and terminate streams after session deletion or token revocation.
7. [done] Correlate MCP `notifications/cancelled` to active calls; ask the provider to cancel before stopping the local task and preserve UNKNOWN when confirmation is absent.
8. [partial] Propagate raw HTTP disconnects only where protocol semantics and provider confirmation make cancellation safe.
9. Run the official MCP Streamable HTTP conformance suite and hostile-input tests.

### Batch C: Runtime and provider parity

1. Load adapters only from validated provider configuration.
2. Perform native handshake and behavior probes.
3. Publish only individually verified capabilities as AVAILABLE.
4. Preserve provider-specific sessions, permission requests, hooks, tools,
   terminal, filesystem, diffs, and elicitation semantics.
5. Maintain a per-provider parity matrix with explicit unsupported/TUI-only
   entries.

### Batch D: release hardening

1. Windows Job Objects and POSIX process-group cleanup.
2. Cross-process health and heartbeat.
3. Credential lifecycle and encrypted vault for officially supported credential
   types only. Never scrape OS keychains or copy raw keychain secrets.
4. Tunnel provider abstraction; no remote exposure until authentication,
   origin policy, revocation and protocol behavior are verified.
5. USB filesystem and safe-eject testing.

## Non-negotiable invariants

- Unknown or partially verified capabilities are never published as AVAILABLE.
- A worker generation change invalidates every message from the old generation.
- Duplicate request IDs never trigger a second provider execution.
- A timeout, worker crash, or disconnect with uncertain provider outcome becomes
  UNKNOWN, not a retry.
- Provider permission prompts fail closed unless an explicit, unexpired approval
  is present.
- No tunnel exposure while the full transport authentication and origin policy
  are incomplete.
- CI success is not a substitute for authenticated live-provider tests or
  physical USB/filesystem tests.

## Validation status

Worker RPC tests include generation mismatch and abandoned-stream cleanup;
Supervisor tests cover stdin startup handoff, readiness forwarding, clean
shutdown, and high-volume worker stdout draining. HTTP tests cover SSE response
negotiation, per-session replay isolation, progress notification forwarding, and
replay-window expiry. Bridge tests verify worker IPC failure becomes UNKNOWN;
gateway tests verify provider stream notifications and terminal state publication. Runtime/provider live-start tests still require installed Claude SDK
or an authenticated Antigravity CLI. Current branch CI must complete before this
batch is marked validated. Do not merge this branch until all required CI jobs pass.
and the remaining integration boundaries are accurately represented in docs.
