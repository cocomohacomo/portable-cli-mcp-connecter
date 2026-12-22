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
is observed. Windows process-tree cleanup uses a kill-on-close Job Object. Guardian now creates every Windows child with `CREATE_SUSPENDED`, assigns it to the Job Object, then resumes its sole initial thread. Provider code cannot execute or create descendants before Job membership is established. Failure to create/assign the Job or resume exactly one initial thread aborts startup; the Job handle is closed and the child is terminated. A regression test
forces 2 MB of post-readiness stdout and verifies that the worker receives EOF
and exits without Guardian having to kill it.

## Provider session lifecycle and MCP stream correction (implementation added; CI validation pending)

- Fixed an unreachable native-stream branch in `MCPGatewayService.call_tool`: provider streaming now executes only when the explicit stream extension is enabled and a progress token is present. Normal calls remain on invoke/result.
- Claude Agent SDK now exposes its public session helpers through adapter operations: list, metadata, transcript messages, fork, delete, rename, tag, subagent list, and subagent transcript. Synchronous SDK helpers run via `asyncio.to_thread`; arguments are validated and session data is returned through the durable adapter result.
- Antigravity ACP now retains negotiated `agentCapabilities`. Session list, load, fork, resume, close, delete, and set-title are guarded by the corresponding advertised capability; unsupported methods fail closed rather than being guessed.
- ACP server-to-client JSON-RPC requests are handled separately from notifications and are no longer incorrectly inserted into the session update queue.
- Added fake SDK tests for Claude session list/fork/metadata/messages/delete and ACP fake-server tests for negotiated list/resume/close/fork behavior.

## Event contract regression fix (implementation added; CI validation pending)

- CI exposed a storage/API boundary defect: StateStore returns SQLite rows with serialized `payload_json`, while Gateway expected a normalized `payload` object.
- SessionEventBridge now converts storage rows into a stable event contract with decoded object-valued payloads. Gateway no longer depends on SQLite serialization details.
- First-run and replayed streams now share the same event shape. Replays return provider events only, not ledger lifecycle transitions.
- Tests verify decoded payloads, storage-field isolation, stable replay IDs/payloads, and no duplicate provider execution.

## MCP Streamable HTTP SSE and provider event integration (implementation added; CI validation pending)

- POST negotiates JSON or a single-message SSE response through `Accept`.
- GET opens an authenticated SSE stream bound to the exact MCP session and bearer token.
- Each MCP session has an independent monotonically increasing event ID and 512-event replay window; another session cannot observe or evict its event history.
- `Last-Event-ID` resumes within that session; stale cursors receive HTTP 409 and future cursors HTTP 400.
- MCP `tools/call` with `_meta.progressToken` publishes terminal/progress notifications while preserving the standard invoke/result behavior. Explicit `_meta.portable-cli-mcp.stream: true` opts into the provider's native adapter stream, persists events through SessionEventBridge, and publishes `notifications/message` plus `notifications/progress` to that session's GET stream.
- A terminal run-state notification is published after stream completion. Historical duplicate runs are not re-published.
- SSE delivery failures do not interrupt an otherwise-running provider operation. Token revocation or MCP session deletion terminates an open SSE stream.
- MCP `notifications/cancelled` is correlated to active tools/call requests by session and JSON-RPC request ID. The gateway asks the native adapter to cancel first; confirmed cancellation becomes CANCELLED, while an unconfirmed/error acknowledgement becomes UNKNOWN. The local call task is then stopped without overwriting that terminal state.
- Current limitation: a raw HTTP disconnect is not itself interpreted as an MCP cancellation notification; it is treated as a transport disconnect and any uncertain provider outcome remains UNKNOWN. Official MCP conformance and cancellation fault-injection validation remain open.

## MCP Streamable HTTP protocol profiles

The transport now has two deliberately separated profiles:

- 2026-07-28: stateless POST-only routing, no protocol session ID, no GET/DELETE event channel, mandatory `MCP-Protocol-Version` and `Mcp-Method` header/body matching, `Mcp-Name` validation for tools/call, and request-scoped SSE for progress/native stream events.
- 2025-03-26, 2025-06-18, and 2025-11-25 compatibility: legacy initialize/session lifecycle, GET SSE, Last-Event-ID replay, DELETE session, and correlated notifications/cancelled. Protocol version is bound to each session; later legacy versions require the version header on subsequent requests.

The modern profile is implemented and is undergoing official conformance validation. It validates required protocolVersion/clientCapabilities metadata, protocol version and method headers, tool-name headers, Base64 sentinels, schema-declared Mcp-Param-* values, Accept negotiation, bounded chunked bodies, and loopback Host/Origin policy. It implements server/discover, tools/list, tools/call, subscriptions/listen, request-scoped SSE, progress/log notifications, input_required results and tools-only capability advertisement. The 2026-07-28 server-stateless conformance scenario reached 28/28, and tool-list, simple-text, progress, custom-header and tool-error scenarios passed on a reviewed head. The 2025-11-25 compatibility run passed initialize, tools/list, simple-text and progress; its logging fixture was corrected to emit three events, and the rerun plus SSE multi-stream scenario remain pending. Protocol-version session binding for legacy revisions has focused regression coverage. Modern profile support must not be inferred from legacy replay tests.

## Platform support policy

- Supported and CI-validated platforms: Windows and Linux (Ubuntu).
- macOS is intentionally unsupported; no macOS compatibility claim or CI job is maintained.
- macOS-specific validation is not a release acceptance gate.

## Behavioral verification gate and session.send

- `portable-cli-mcp verify <provider>` runs the real operation through the isolated worker and publishes the capability only when the observed reply is correct. `verification.py` lists the probes; a capability without a probe cannot be verified. Only `session.send` has one.
- A verification is bound to a fingerprint of CLI version and size, adapter settings, host and OS user. A mismatch, or a failed or interrupted recheck, leaves the capability UNKNOWN.
- `session.send` is implemented for both providers and reports provider errors as FAILED runs. Claude workers accept `cli_path`.
- Tested with a fake ACP agent through the real Runtime/Guardian/worker path, and with fake SDK clients for Claude. A real signed-out Claude CLI was correctly refused.
- ACP permission responses are nested as the ACP schema requires, a duplicate request ID returns the original answer, and a relative Antigravity `workspace` works as documented. Approvals have no automatic probe, but were tried by hand: on 2026-12-23 (JST) signed-in Claude and Antigravity CLIs on a Windows 10 PC answered, wrote a file and ran an approved command through Claude and ngrok. Continuing an Antigravity conversation, cancelling and refusing were not tried there yet.

## Claude on the web

- `serve --tunnel`, background runs with `run.result`, and public request limits are implemented. See `SECURITY_AND_TRANSPORT_STAGE_v0.1.md` for the design and `CLAUDE_WEB_SETUP.md` for the setup steps.
- Tested end to end with the official MCP Python SDK client over TLS: OAuth, tool list, short and long runs, and approval, using a stand-in for `agy acp` and for ngrok.
- Not yet tested: the real ngrok agent, a connection from Claude on the web, signed-in CLIs, and a physical USB drive.

## Residual work register

| Priority | Area | Remaining work | Acceptance evidence |
|---|---|---|---|
| P0-1 | Windows process lifecycle | Windows Job Object assignment, suspended startup, descendant cleanup and abrupt Guardian-death fault injection pass Windows CI. Remaining: authenticated installed-provider process-tree validation and physical host shutdown testing, which require a dedicated host | Windows Python 3.11/3.12/3.13 matrix; dedicated provider-installed fault injection |
| P0-2 | MCP Streamable HTTP | Targeted official 2026-07-28 stateless and 2025-11-25 stateful conformance scenarios pass CI. Added hostile HTTP framing, chunk/trailer, custom-header, duplicate-header, duplicate-JSON-member, non-standard-number and JSON-RPC envelope rejection tests. Added deterministic seeded schema/header corpus and Hypothesis property-based tests with a committed JSONL regression corpus; remaining: full protocol schema matrix and sustained fuzz/soak campaign. Resources/Prompts/Sampling/Elicitation remain outside the tools-only gateway | Official conformance jobs, `tests/test_p0_acceptance.py`, `tests/test_p0_protocol_strictness.py` |
| P0-3 | Worker RPC | Bounded queues/leases, expiry, deadlines, EOF shutdown, active stream cleanup and IPC cancellation race tests pass CI. Added 512-call burst coverage and a six-second authenticated synthetic-worker soak smoke test with health probes and p50/p95/p99 latency metrics; standalone runner supports up to one-hour soak. Remaining: dedicated-host authenticated Claude/Antigravity crash/restart, generation fencing under real provider load, and host shutdown validation | `tests/test_p0_acceptance.py`, `tests/run_worker_rpc_soak.py`, `tests/test_supervisor.py`; dedicated provider-worker fault injection |
| P1 | Claude | Permission callback, declarative PreToolUse deny hooks, MCP controls, session store/subagent helpers implemented. Remaining: custom tool lifecycle, complete hook event coverage, live authenticated CLI/session tests, version-specific parity matrix | SDK minimum/latest contract tests, fake SDK tests, authenticated live CLI matrix |
| P1 | Antigravity | ACP filesystem, terminal lifecycle, form elicitation, permission and cancellation handling implemented with fake-provider coverage. Remaining: complete negotiated-method/schema audit and authenticated live ACP conformance | ACP protocol fixture matrix and authenticated Antigravity CLI tests |
| P1 | Security | Host-bound MCP credential set/status/rotate/delete CLI is implemented with verified writes, expected-current guarded rotation and rollback. Remaining: real OS-keyring integration, native CLI auth lifecycle, recovery/re-auth drills, threat-model review | Windows/Linux keyring integration tests, rotation/rollback/recovery fault injection, secret-leak scans |
| P1 | Operations | Implemented atomic cross-process heartbeat/status registry, one-second refresh, five-second freshness lease, redacted health snapshot and live `status` CLI reader. Remaining: operational soak under real USB/network/filesystem interruption and external monitoring integration | `src/portable_cli_mcp/status_registry.py`, `tests/test_status_registry.py`, `tests/test_runtime.py`; dedicated-host heartbeat expiry/recovery checks |
| P2 | Remote | ngrok lifecycle is implemented. Remaining: check with the real agent on Windows without administrator rights, and a real Claude web connection | `tests/test_tunnel.py`; run of `CLAUDE_WEB_SETUP.md` on the target PC |
| P2 | Portability | USB filesystem, sudden removal, safe-eject and WAL compatibility | physical test matrix |
| P2 | Release | Packaging, upgrade, rollback and clean-machine install | release artifact smoke tests |

## Ordered implementation batches

### Batch A: Worker process boundary (implementation integrated; validation pending)

1. [done] Define validated worker launch configuration and ephemeral IPC secret handoff over stdin.
2. [done] Start the fixed provider worker under Guardian and verify its readiness handshake.
3. [done] Register the generation-pinned proxy with AdapterHost from Runtime configuration.
4. [done] Add worker-generation identity to every RPC request and response.
5. [done] Route invoke, stream, cancel, health and close through that proxy API.
6. [done] Apply bounded stream leases, bounded concurrency, backpressure, request correlation, finite timeouts and absolute deadline propagation.
7. [done] Mark the affected provider's in-flight ledger runs UNKNOWN on worker death.
   Never automatically replay non-idempotent operations.
8. [done] Add fault injection for parent-liveness EOF, active stream cleanup, delayed/duplicate terminal response suppression, stale generation, malformed frame, and consumer disconnect. Full authenticated live-provider crash/restart remains an integration acceptance check.

### Batch B: MCP streaming transport (partial implementation added)

1. [done] Negotiate JSON versus SSE responses for POST requests.
2. [done] Add authenticated GET SSE streams with bearer-scoped event IDs, bounded replay, and `Last-Event-ID` recovery.
3. [done] Reject stale replay cursors with HTTP 409 and enforce payload limits.
4. [done] Add transport tests for replay, response negotiation, chunked framing, custom parameter headers, cancellation, shutdown, and replay-window expiry.
5. [done] Wire SessionEventBridge provider stream events to session-scoped SSE notifications when the MCP progress token is supplied.
6. [done] Isolate each session's event buffer and terminate streams after session deletion or token revocation.
7. [done] Correlate MCP `notifications/cancelled` to active calls; ask the provider to cancel before stopping the local task and preserve UNKNOWN when confirmation is absent.
8. [partial] Propagate raw HTTP disconnects only where protocol semantics and provider confirmation make cancellation safe.
9. [partial] Run the official MCP Streamable HTTP conformance suite and hostile-input tests; 2026-07-28 core scenarios passed, while the corrected 2025 logging fixture and SSE multi-stream scenario await a green rerun.

### Batch C: Runtime and provider parity

1. [done] Load adapters only from validated provider configuration.
2. [partial] Perform native handshake and behavior probes. `session.send` and `session.resume` have probes; other operations do not.
3. [done] Publish only individually verified capabilities as AVAILABLE.
4. [partial] Claude public SDK session listing, metadata, transcript, fork, delete, rename, tag, and subagent helpers are now exposed; finish permissions, hooks, tools, and MCP controls.
5. [partial] Antigravity ACP session list/load/fork/resume/close/delete/set-title are capability-gated; finish filesystem, terminal, elicitation, and complete permission/cancellation mapping.
6. Maintain a per-provider parity matrix with explicit unsupported/TUI-only entries.

### Batch D: release hardening

1. [implemented; CI validation pending] Windows `CREATE_SUSPENDED` + Job assignment + primary-thread resume, abrupt Guardian kill/descendant fault injection, plus POSIX process-group cleanup regression coverage.
2. Cross-process health and heartbeat.
3. Credential lifecycle and encrypted vault for officially supported credential
   types only. Never scrape OS keychains or copy raw keychain secrets.
4. [done] ngrok tunnel, behind OAuth, origin policy and revocation. Real-agent check remains.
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

Worker RPC tests include generation mismatch, duplicate terminal suppression,
abandoned-stream cleanup, finite timeout/deadline validation, parent stdin EOF,
and active stream cleanup. Authenticated IPC tests verify server shutdown cancels
in-flight handlers. Supervisor tests cover stdin startup handoff, readiness
forwarding, clean shutdown, high-volume worker stdout draining, suspended Windows
startup and abrupt Guardian death terminating child/descendant processes. HTTP
tests cover SSE response negotiation, per-session replay isolation, progress and
severity-filtered log notifications, custom parameter headers, chunked framing,
shutdown cancellation, and replay-window expiry. Bridge tests verify worker IPC
failure becomes UNKNOWN; gateway tests verify provider stream notifications and
terminal state publication. Native-provider fake tests cover Claude session helpers and negotiated Antigravity session lifecycle methods. Runtime/provider live-start tests still require installed Claude SDK
or an authenticated Antigravity CLI. Current branch CI must complete before this
batch is marked validated. Do not merge this branch until all required CI jobs pass and the remaining integration boundaries are accurately represented in docs.


## Windows process-tree hardening batch

- Guardian creates a Windows Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, assigns the worker process, and retains the handle for the worker lifetime.
- If Guardian exits unexpectedly, Windows closes the handle and terminates assigned descendants. If Job creation or assignment fails, startup aborts instead of silently degrading.
- Windows children are created suspended; Guardian verifies exactly one initial thread, assigns the process to the kill-on-close Job, and resumes that thread only after successful assignment. This closes the spawn-to-assignment execution race. Any unexpected thread count or resume failure fails closed.
- POSIX continues to use a new session/process group and TERM-to-KILL escalation.
- Windows regression tests verify the child cannot execute before Job assignment, starts only after the primary thread is resumed, and that abrupt Guardian termination closes the Job Object and terminates child plus grandchild. These tests await Windows CI acceptance.


## P0 acceptance hardening update

The automated hardening batch is tracked in `docs/P0_ACCEPTANCE_HARDENING_BATCH_2026-12-22.md`. It adds hostile HTTP framing/custom-header tests and authenticated worker RPC load/stream-saturation tests. P0 is not declared fully closed until the dedicated-host provider/host-shutdown checks and long-duration real-provider crash/restart checks are completed.


## P0 JSON-RPC and worker-recovery update

The next hardening batch is tracked in `docs/P0_JSONRPC_WORKER_RECOVERY_2026-12-22.md`. It adds strict HTTP/JSON-RPC parsing and a Supervisor crash/restart test that verifies generation replacement. Hosted CI success does not close the dedicated-host authenticated provider and physical shutdown acceptance checks.


## P0 schema fuzz and generation fencing update

The current batch is tracked in `docs/P0_SCHEMA_FUZZ_AND_GENERATION_FENCE_2026-12-22.md`. It adds deterministic seeded schema/header boundary coverage, stale-generation rejection against a replacement worker, and a 512-request authenticated RPC load sample. It does not claim long-duration or authenticated real-provider soak acceptance.


## P0 property-based fuzz update

The current batch is tracked in `docs/P0_PROPERTY_FUZZ_2026-12-22.md`. Hypothesis generates nested property paths, safe numeric boundaries, duplicate nested JSON members, UTF-8 Base64 values and invalid header tokens. A committed JSONL corpus is replayed on every CI run. This is bounded deterministic property testing, not an exhaustive JSON Schema implementation or a sustained fuzz/soak campaign.


## P0 Worker RPC soak update

The current batch is tracked in `docs/P0_WORKER_RPC_SOAK_2026-12-22.md`. CI now runs a bounded six-second authenticated synthetic-worker soak with periodic health probes and request/response accounting. `tests/run_worker_rpc_soak.py` supports dedicated-host synthetic runs up to one hour. This does not close authenticated live-provider crash/restart or physical host shutdown acceptance.


## P1 operations heartbeat update

The current batch is tracked in `docs/P1_OPERATIONS_HEARTBEAT_STATUS_2026-12-22.md`. Runtime writes atomic redacted status snapshots with a one-second heartbeat and five-second lease; the status CLI reads the live cross-process registry and distinguishes fresh, stale and not-running states. Dedicated-host storage interruption and external monitoring integration remain open.
