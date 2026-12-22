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

## Residual work register

| Priority | Area | Remaining work | Acceptance evidence |
|---|---|---|---|
| P0-1 | Windows process lifecycle | [implemented; CI pending] CREATE_SUSPENDED + Job assignment + primary-thread resume; kill-on-close descendant-tree regression and abrupt Guardian-termination child/descendant fault-injection tests added. Remaining: Windows CI acceptance | Windows matrix plus descendant-tree and abrupt Guardian-termination fault injection |
| P0-2 | MCP Streamable HTTP | [implemented; targeted official conformance CI pending] 2026-07-28 stateless POST with server/discover, subscriptions/listen, tool calls, request-scoped SSE, progress/log notifications, input_required results, Base64 Mcp-Name and schema-declared Mcp-Param validation; 2025-03-26/06-18/11-25 stateful compatibility with version-bound sessions, GET SSE replay, DELETE, logging and cancellation. Remaining: final 2025 SSE multi-stream run and full JSON-RPC/schema edge matrix; resources/prompts/sampling/elicitation server capabilities remain outside this tools-focused gateway | Official targeted MCP scenarios plus transport regression tests |
| P0-3 | Worker RPC | [implemented; CI pending] bounded pull queues, active-poll lease renewal, abandoned stream expiry, idempotent slot release, concurrent terminal/close/expiry tests, finite timeout and absolute deadline enforcement, worker stdin-EOF shutdown, in-flight IPC handler cancellation, bounded shutdown waits and active stream cleanup | deterministic race tests, worker EOF shutdown and IPC cancellation tests |
| P1 | Claude | [partial implementation] Durable SDK permission callback, public session controls, MCP status/toggle/reconnect, declarative PreToolUse deny hooks and safe non-secret MCP config are implemented. Remaining: full hook event surface, custom tool registration/lifecycle, host credential injection for authenticated MCP, SDK-version compatibility matrix, live authenticated CLI tests and behavior-based capability promotion | Fake SDK tests + authenticated live CLI tests + SDK version matrix |
| P1 | Antigravity | [partial implementation] Workspace-confined read/write, approval-gated writes and terminal process lifecycle, permission option mapping, form elicitation via structured approval, request cancellation and negotiated session operations implemented. Remaining: URL elicitation, ACP session/update translation coverage, cancellation race matrix, provider-version conformance and live authenticated CLI tests | ACP fixture tests + live CLI protocol verification |
| P1 | Security | Credential lifecycle, rotation, revocation, backup and recovery | threat-model and recovery tests |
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
2. [partial] Perform native handshake and behavior probes.
3. [done] Publish only individually verified capabilities as AVAILABLE.
4. [partial] Claude public SDK session listing, metadata, transcript, fork, delete, rename, tag, and subagent helpers are now exposed; finish permissions, hooks, tools, and MCP controls.
5. [partial] Antigravity ACP session list/load/fork/resume/close/delete/set-title are capability-gated; finish filesystem, terminal, elicitation, and complete permission/cancellation mapping.
6. Maintain a per-provider parity matrix with explicit unsupported/TUI-only entries.

### Batch D: release hardening

1. [implemented; CI validation pending] Windows `CREATE_SUSPENDED` + Job assignment + primary-thread resume, abrupt Guardian kill/descendant fault injection, plus POSIX process-group cleanup regression coverage.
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


## Claude Agent SDK parity implementation batch (in progress)

- Added a durable permission callback backed by the shared ApprovalBroker. Every permission request is bound to the active adapter request, redacted before persistence, time-bounded, and denied when no broker, explicit approval, or timely decision exists.
- Worker startup now constructs the Claude adapter with the same shared approval database used by the MCP approval commands.
- Added public SDK client operations for live permission-mode changes, model changes, context usage, file rewind, background task stop, MCP server status/toggle/reconnect.
- Added typed SDK options for allowed/disallowed tools, MCP server declarations, settings sources, system prompt, additional directories, budget, and fallback model.
- Added declarative PreToolUse deny hooks. Arbitrary user Python callbacks are intentionally not accepted over JSON worker configuration.
- bypassPermissions is rejected. MCP credentials in worker configuration (env, headers, tokens, API keys, passwords, or URL userinfo) are rejected; authenticated MCP server credential injection remains gated on a host-bound credential provider.
- Added fake-SDK tests for durable allow/deny decisions, fail-closed behavior, dynamic controls, unsafe permission mode rejection, and credential rejection.
- Remaining: SDK-version compatibility checks, complete hook event coverage, MCP server credential broker integration, native tool/custom-tool registration lifecycle, live Claude CLI authenticated integration tests, and behavioral capability promotion. No capability is marked AVAILABLE by configuration alone.


## P1 native adapter parity batch (implementation started; CI validation pending)

### Claude Agent SDK

- The worker receives the same shared ApprovalBroker database as the Antigravity adapter. SDK can-use-tool requests are durably queued with provider/request correlation, redacted details, bounded timeout, and fail-closed deny on timeout, missing broker, or explicit denial.
- SDK options now cover allowed/disallowed tools, MCP server declarations, settings sources, system prompt, extra directories, max budget, fallback model, and existing cwd/model/max-turns/permission mode.
- Authenticated remote MCP servers now use non-secret `auth_ref` identifiers in portable config. The adapter resolves them through the host OS keyring at connection time and injects the secret into in-memory SDK headers only. Embedded headers, environment blocks, URL userinfo, and secret-like fields remain rejected. Missing references or untrusted/unavailable keyring backends fail closed.
- Declarative PreToolUse deny hooks are supported. Arbitrary Python callbacks are not deserialized from JSON. Full lifecycle hook event coverage and native custom-tool registration remain open.
- Added public SDK client operations for live permission-mode and model changes, context usage, file rewind, background task stop, MCP server status, enable/disable, and reconnect.
- The dangerous bypassPermissions mode is rejected at adapter construction and runtime mode changes.
- Added fake SDK tests for approval allow/deny, fail-closed behavior, client controls, unsafe modes, credential-bearing config rejection, host credential reference resolution, and settings/MCP isolation.

### Antigravity ACP client services

- ACP initialize now advertises the implemented filesystem and terminal client capabilities.
- fs/read_text_file is confined to the configured workspace and bounded to 4 MiB by the actual read operation (not a racy stat-only check). fs/write_text_file is workspace-confined, bounded to 2 MiB, requires explicit durable approval, and uses temporary-file replacement.
- terminal/create uses argv-based process creation without a shell, requires explicit approval, confines cwd to the workspace, filters inherited environment to a small host-safe allowlist, rejects secret-like env names and protected variable overrides, and caps captured output at 1 MiB.
- terminal/output, wait_for_exit, kill, and release are implemented. Commands are bounded to a 300-second wait; the Worker process Job Object/Guardian boundary owns descendant cleanup.
- session/request_permission is mapped to ACP one-shot allow/reject options. Form elicitation can return structured content supplied through approval-decide --decision-json after basic schema validation; URL elicitation remains declined.
- ACP $/cancel_request now cancels the corresponding pending client-side request and returns the protocol-specific cancelled response. Session prompt cancellation remains outcome-unknown because ACP notification delivery is not a completion acknowledgement.
- Added fake ACP tests for workspace escape protection, approved writes, terminal lifecycle, secret environment rejection, permission decisions, form elicitation, and cancellation.

### Current acceptance boundary

- The implementation is protocol/fake-provider tested only. No real Claude account, Antigravity account, live CLI credentials, or hardware USB filesystem was used.
- Capability manifests remain UNKNOWN. No SDK import, ACP initialize, configuration, or fake test alone promotes a capability to AVAILABLE.
- PR #4 P0 merge gate is still separate. P1 work is staged on PR #5, based on the P0 branch; do not merge P1 until P0 is merged and the current P1 head has a fully green cross-platform matrix.


## P1 hardening follow-up

- ACP session/new now confines the requested cwd to the configured workspace, matching filesystem and terminal operations. Paths outside the workspace and missing/non-directory targets are rejected before the provider receives the session request.
- Claude remote MCP configuration now recursively rejects secret-bearing keys in nested objects and arrays (including camelCase access-token/client-secret fields), while preserving the explicit non-secret auth_ref/auth_header/auth_prefix controls.
- Added regression coverage for ACP session cwd escape/missing-directory rejection and nested MCP credential rejection.

- Claude Agent SDK receives `setting_sources=[]` by default and `strict_mcp_config=True` explicitly, avoiding ambient host settings and undeclared host MCP servers. Explicit user/project/local setting sources remain configurable.
- Remote Claude MCP credentials are host-bound: portable configuration stores only `auth_ref`; the SDK receives the resolved header in memory immediately before client construction. Secret values are not written to portable config, worker startup JSON, or the approval/event ledger.
- ACP file reads enforce the 4 MiB cap against bytes actually read, protecting against a file growing after a preliminary metadata check.
- Native worker option schemas now validate provider-specific types, finite timeout/budget bounds, safe setting-source names, and bounded string arrays before worker startup.
- Remaining: run the full P1 cross-platform CI after P0 is merged, validate against installed supported Claude Agent SDK versions, test real OS keyring backends on Windows/macOS/Linux, and perform authenticated live Claude/Antigravity integration tests.

- HostCredentialBroker now accepts only exact trusted OS-keyring backend module names or their submodules; lookalike module prefixes such as `keyring.backends.WindowsEvil` are rejected. Added a regression test for the prefix-confusion case.
