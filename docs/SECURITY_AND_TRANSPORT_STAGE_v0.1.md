# Security, Approval, HTTP and IPC Stage v0.1

## Implemented

- TokenBroker issues high-entropy bearer tokens, stores only SHA-256 digests, applies exact or provider-wildcard scopes, supports expiry and revocation, and exposes a one-time token display workflow.
- ApprovalBroker persists pending human decisions. ACP agent-originated permission requests are routed to it when supplied to the Antigravity adapter. Missing/expired decisions are denied/cancelled; no implicit approval.
- MCP HTTP JSON request/response endpoint supports initialize, tools/list, tools/call, ping and session deletion. Every request requires a valid bearer token with the `mcp:connect` scope; tool listing/invocation additionally checks capability scopes. Server binds only to loopback.
- Authenticated loopback JSON-RPC IPC provides request/response correlation and shared-secret verification for worker-process integration.
- CLI commands: `token-issue`, `token-revoke`, `approval-list`, `approval-decide`, and `serve`.

## Explicit limitations

- HTTP transport is JSON request/response mode only. SSE server-push, resumable event streams, full protocol negotiation and remote tunnel lifecycle are not implemented. Do not describe this stage as complete MCP Streamable HTTP parity.
- Runtime does not yet auto-register provider adapters from configuration. AdapterHost and Gateway integration points exist, but provider process isolation/IPC wiring is not complete.
- IPC currently provides an authenticated loopback primitive; supervisor/guardian and AdapterHost do not yet route all provider requests through it.
- Approval decision CLI is an operator interface, not a polished approval UI. ACP response mapping is limited to known one-shot allow/reject option kinds; unsupported request shapes fail closed.
- Token storage is hash-only, not a recoverable encrypted credential vault. Provider credentials remain in their supported host-native stores.
- Antigravity ACP cancellation sends the protocol notification but reports unconfirmed to the durable bridge because ACP does not provide a correlated cancellation acknowledgement in this path.

## Operations

Issue a scoped token (shown once):
```sh
portable-cli-mcp --root ./portable-runtime token-issue --scope mcp:connect --scope claude:session.send --ttl 86400
```

Run the local JSON-mode endpoint:
```sh
portable-cli-mcp --root ./portable-runtime serve --host 127.0.0.1 --port 8765
```

List and decide pending approvals:
```sh
portable-cli-mcp --root ./portable-runtime approval-list
portable-cli-mcp --root ./portable-runtime approval-decide APPROVAL_ID --allow
portable-cli-mcp --root ./portable-runtime approval-decide APPROVAL_ID
```

The endpoint intentionally rejects non-loopback bind addresses. A tunnel must terminate behind equivalent authentication and must not be enabled until its lifecycle, origin policy and revocation behavior are implemented and tested.
