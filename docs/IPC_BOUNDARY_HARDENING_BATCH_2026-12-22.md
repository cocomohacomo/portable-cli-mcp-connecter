# IPC Boundary Hardening Batch

## Implemented

The authenticated loopback IPC primitive now enforces:

- JSON-RPC 2.0 request envelopes and object-only parameters.
- Per-request high-entropy correlation IDs and strict response-ID matching.
- Loopback-only bind and client destinations.
- Minimum secret length and constant-time bearer comparison.
- Bounded frame sizes, bounded concurrent connections, and bounded stream-reader buffers.
- UTF-8 JSON framing with strict newline termination and rejection of malformed/non-object frames.
- Sanitized remote exceptions. Arbitrary exception messages are not returned because provider errors can contain credentials or prompt data.
- Explicit timeout errors that state the remote outcome may be unknown.
- Deterministic connection closure on success, protocol errors, oversized frames, and cancellation.

Tests cover authenticated round trips, unknown methods, exception redaction, invalid authentication, oversized frames, and non-loopback rejection.

## Not yet implemented

This is transport hardening, not completion of the process bridge. The following remain separate acceptance gates:

1. A provider-worker protocol and worker-side host implementation.
2. Guardian-to-worker IPC endpoint provisioning and authenticated startup handshake.
3. AdapterHost proxy registration and provider lifecycle RPCs.
4. Backpressured streaming over IPC, including consumer disconnect propagation.
5. Correlated cancellation acknowledgement and durable reconciliation of uncertain outcomes.
6. Worker restart generation IDs so late responses from a prior process cannot satisfy a new request.
7. Windows Job Object process-tree ownership and cleanup.

Until those are implemented and behaviorally tested, the runtime must not claim that native provider execution is fully isolated through IPC. The current in-process AdapterHost remains the execution path, and the IPC primitive must not be treated as a complete adapter bridge.

## Security invariants for the next stage

- IPC binds only to loopback; never expose it through the MCP tunnel.
- A fresh secret is generated per runtime start and is never persisted in logs or the SQLite event ledger.
- The secret is passed only through a private child environment or inherited private handle, never command-line arguments.
- Every worker handshake binds provider ID, PID, protocol version, and worker generation.
- Requests are bounded by size, concurrency, and deadline.
- A disconnected or restarted worker produces an UNKNOWN outcome unless the provider confirms cancellation/completion.
- No automatic replay of non-idempotent operations.
