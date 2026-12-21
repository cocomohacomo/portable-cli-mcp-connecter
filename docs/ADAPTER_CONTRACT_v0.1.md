# Adapter Contract and Capability Registry v0.1

## Purpose

This layer defines the stable boundary between the portable runtime, the future MCP Gateway, and provider-native adapters. It does not pretend that Claude Code and Antigravity expose identical features. Provider-specific operation names and payload schemas remain intact.

## Capability manifest

Each adapter reports a versioned `ProviderCapabilities` manifest after probing its installed CLI/SDK and selected transport.

Required provider metadata:

- `provider_id`: stable lowercase identifier (for example `claude` or `antigravity`)
- `provider_version`: detected CLI/SDK version, never a guessed version
- `adapter_version`: adapter implementation version
- `primary_interface`: actual active native interface (Agent SDK, ACP, or an explicitly named fallback)
- `detected_at`: UTC timestamp
- `diagnostics`: non-secret probe notes

Each capability records a stable provider-scoped ID, title, status, native interface, input/output JSON Schemas, limitations, and evidence.

### Status semantics

| Status | Meaning | Callable |
|---|---|---|
| `available` | Detected and verified for this installed provider version | Yes |
| `partial` | Some documented behavior is available, but parity/constraints remain | No, unless a later explicit operation split is added |
| `unavailable` | Probe confirms the feature cannot be used in this environment | No |
| `unknown` | Not probed, ambiguous, or evidence is insufficient | No |

Unknown is the initial safe state. A feature's existence in a vendor's documentation does not make it available on the current machine. The registry rejects duplicate provider IDs and duplicate capability IDs. Replacing a provider manifest requires an explicit replace operation.

## Adapter contract

The asynchronous `NativeAdapter` protocol requires:

- `provider_id`
- `detect_capabilities()`
- `start()`
- `invoke(AdapterRequest)`
- `stream(AdapterRequest)`
- `cancel(request_id)`
- `health()`
- `close()`

Requests carry a stable request ID, native operation name, structured payload, optional provider session ID, deadline, and idempotency key. Results must echo the request ID. Events carry stable event IDs and strictly increasing sequence numbers. Native event types and payloads are retained instead of flattening them into generic text.

The `AdapterHost` is the admission boundary: it probes before registration, verifies provider identity, requires an `available` capability before invocation/streaming, checks readiness, verifies request correlation, and rejects non-monotonic event sequences. Adapter process isolation remains the Supervisor's responsibility; this host is the in-process contract and test boundary.

## Security and resilience rules

1. Never infer support from a provider name or documentation alone.
2. Never execute `partial`, `unknown`, or `unavailable` capabilities.
3. Keep provider-specific authorization/approval semantics in the adapter; the host must not auto-approve.
4. Do not retry non-idempotent operations automatically.
5. Preserve event IDs and sequence numbers for durable replay/deduplication in the later Session/Event Bridge.
6. Do not include credentials, raw environment variables, or sensitive prompt content in capability diagnostics.
7. Adapter failure must be isolated by the process supervisor; a provider failure must not disable other providers.

## Implemented in this stage

- Typed capability and provider manifests.
- Thread-safe registry with fail-closed operation resolution.
- Async native adapter protocol and structured request/result/event/health types.
- AdapterHost admission checks and lifecycle cleanup.
- Unit tests for status gating, duplicate registration, schema isolation, request correlation, event ordering, and cleanup.

## Explicitly not implemented yet

- Claude Agent SDK adapter.
- Antigravity ACP client/adapter.
- MCP Streamable HTTP Gateway and tool/resource registration.
- Persistent capability manifest history and CLI-version parity diff.
- Approval bridge, credential broker, tunnel manager, and cross-process adapter IPC.
