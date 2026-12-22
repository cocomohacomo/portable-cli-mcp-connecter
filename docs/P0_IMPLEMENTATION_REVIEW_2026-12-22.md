# P0 Implementation Review (2026-12-22)

## Review scope

Reviewed the consolidated P0 batch on feat/windows-suspended-job-assignment before final CI acceptance:

- Windows suspended process creation and Job Object assignment.
- MCP Streamable HTTP 2026-07-28 stateless and 2025-03-26 / 2025-06-18 / 2025-11-25 stateful compatibility profiles.
- Worker RPC stream ownership, idle leases, cancellation, deadlines and generation fencing.
- CI matrix concurrency and official MCP conformance harness wiring.

## Pass 1: process lifecycle and security

- Verified Windows children are created with CREATE_SUSPENDED.
- Verified kill-on-close Job assignment occurs before the primary thread is resumed.
- Primary-thread enumeration requires exactly one initial thread; resume must observe suspend count 1. Unexpected states fail closed.
- Startup failure paths terminate the suspended child and close the Job handle.
- Added Windows regression tests for no execution before assignment, Job-close descendant-tree termination, and abrupt Guardian process termination while its child and grandchild are running.
- Confirmed the optional anonymous transport mode is disabled by default and accepts unauthenticated requests only from loopback peers. Production bearer validation remains the default.
- Host and Origin checks remain active in anonymous-loopback test mode.

## Pass 2: MCP protocol and HTTP transport

- Separated the 2026-07-28 stateless POST profile from legacy stateful session profiles.
- Implemented server/discover, tools/list, tools/call, and subscriptions/listen for the modern profile; modern ping, initialize, GET and DELETE are not exposed.
- Enforced required protocolVersion/clientCapabilities metadata (clientInfo remains optional), protocol-version/header agreement, method/name header agreement, JSON-RPC error mapping, weighted POST Accept negotiation, bounded Content-Length/chunked body framing, strict loopback Host/Origin validation, and request-scoped SSE.
- Implemented Base64 sentinel decoding for Mcp-Name and schema-declared x-mcp-header / Mcp-Param-* mirroring, including nested properties, duplicate-name rejection, safe integer handling, string/boolean comparison, null/missing checks and invalid annotation filtering.
- Modern progress and log notifications are streamed before the final tool result. Log notifications obey the negotiated severity threshold. The input_required result discriminator is preserved for multi-round-trip requests. The conformance fixture now emits three progress events for the progress scenario. Disconnect and shutdown paths cancel or terminate active work.
- Legacy protocol version is bound to each session; legacy GET SSE replay, Last-Event-ID, DELETE and cancellation remain available. Legacy logging/setLevel is session-scoped.
- MCP tool catalog now exposes provider-native JSON Schemas. Internal durable request_id values are derived from the bearer identity, JSON-RPC id and argument fingerprint, rather than being imposed as a user-facing MCP argument. Existing wrapped calls remain accepted for compatibility.
- Added focused tests for discovery, version mismatch, request-scoped SSE, disconnect cancellation, subscription acknowledgement, custom parameter headers, legacy version binding and anonymous-loopback isolation.
- Added official conformance CI scenarios for the implemented tools/transport surface. The gateway intentionally advertises tools only; the full suite for resources, prompts, sampling and elicitation is not claimed as implemented.

## Pass 3: worker RPC and CI execution control

- Verified stream slot ownership is released once across terminal delivery, explicit close and idle expiry.
- Closing a stream wakes a waiting pull; active empty polls renew the lease, while abandoned streams expire.
- Finite bounded relative timeouts and timezone-aware absolute ISO-8601 deadlines are enforced in the worker process.
- Worker stdin EOF invokes server shutdown; shutdown cancels in-flight authenticated IPC handlers, closes active streams, releases stream slots and closes the adapter.
- Added tests for terminal/close races, waiting-pull expiry, active lease renewal and deadline enforcement. Existing worker-generation fencing and duplicate terminal suppression remain.
- Changed CI concurrency from one workflow-wide group to per-OS/Python matrix job groups. A queued macOS matrix job can no longer hold all newer OS jobs behind a single workflow lock.

## Findings fixed during review

1. A Windows test referenced a nonexistent subprocess.CREATE_SUSPENDED constant. It now uses the documented Win32 flag value.
2. An SSE keepalive byte literal contained escaped backslash characters instead of actual CR/LF bytes. Corrected.
3. MCP tool schemas exposed internal bridge envelope fields (request_id, nested arguments). Tool schemas now expose provider-native input schemas; the HTTP adapter creates the durable envelope internally.
4. The modern protocol profile initially lacked discovery, subscription acknowledgement and schema-declared parameter-header validation. These are now implemented and covered by focused tests.
5. Six Ubuntu/Windows matrix jobs occupied available concurrent slots while macOS cells remained queued. CI now uses a separate macOS matrix capped at three concurrent jobs and caps the combined Ubuntu/Windows matrix at two concurrent jobs. Per-matrix-cell concurrency keys cancel superseded cells. The workflow-wide lock and dependency gate were removed so macOS jobs can start while stale non-Mac jobs drain, with non-Mac parallelism deliberately limited to leave runner capacity for macOS.

## Remaining acceptance gates

- Official MCP conformance evidence on PR #4: 2026-07-28 server-stateless 28/28; tools/list 4/4; simple-text 2/2; progress 2/2; custom-header validation 10/10; tool-error 2/2. The 2025-11-25 compatibility pass reached initialize 3/3, tools/list 3/3, simple-text 2/2 and progress 2/2. Its logging scenario expected three messages while the fixture emitted one; the fixture now emits three and the rerun is pending. The 2025 SSE multi-stream scenario has not yet run on a green conformance pass. Final CI matrix and all targeted MCP conformance scenarios must pass on the current PR head.
- Windows CI must validate the suspended-start, Job Object descendant-tree and abrupt Guardian-termination fault-injection tests. User-hosted Windows hardware validation remains a separate operational check.
- Worker stdin-EOF detection, active-stream cleanup, in-flight IPC cancellation and generation-fenced duplicate terminal handling now have focused tests. The final current-head CI run must validate these paths; a real provider-backed worker process crash/restart remains an integration acceptance check.
- Full MCP server capabilities outside this product's tools-only gateway (resources, prompts, sampling and elicitation) are not part of this P0 transport claim.
- USB sudden-removal, safe-eject and filesystem/WAL tests require physical hardware.

## Merge policy

main is unchanged by this implementation batch. Merge only after all required CI jobs pass and the remaining P0 acceptance gates are reviewed.
