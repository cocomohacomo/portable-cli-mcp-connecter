# Security, Approval, HTTP and IPC Stage v0.1

## Implemented

- TokenBroker issues high-entropy bearer tokens, stores only SHA-256 digests, applies exact or provider-wildcard scopes, supports expiry and revocation, and exposes a one-time token display workflow.
- HostCredentialBroker stores MCP remote-server credentials only in recognized host OS keyring backends. Writes and rotations are read-back verified; failed updates attempt verified rollback. Rotation accepts an expected-current value to reject stale state observed before the write; the OS keyring API does not provide a cross-process atomic compare-and-swap guarantee. Delete is read-back verified.
- ApprovalBroker persists pending human decisions. ACP agent-originated permission requests are routed to it when supplied to the Antigravity adapter. Missing/expired decisions are denied/cancelled; no implicit approval.
- MCP HTTP JSON request/response endpoint supports initialize, tools/list, tools/call, ping and session deletion. Every request requires a valid bearer token with the `mcp:connect` scope; tool listing/invocation additionally checks capability scopes. Server binds only to loopback.
- Authenticated loopback JSON-RPC IPC provides request/response correlation and shared-secret verification for worker-process integration.
- CLI commands: `token-issue`, `token-revoke`, `credential-set`, `credential-rotate`, `credential-status`, `credential-delete`, `approval-list`, `approval-decide`, and `serve`. Credential set/rotate require a real interactive TTY and use hidden prompts; redirected stdin, argv, and environment-variable secret input are refused.

## Explicit limitations

- HTTP transport is JSON request/response mode only. SSE server-push, resumable event streams, full protocol negotiation and remote tunnel lifecycle are not implemented. Do not describe this stage as complete MCP Streamable HTTP parity.
- Runtime does not yet auto-register provider adapters from configuration. AdapterHost and Gateway integration points exist, but provider process isolation/IPC wiring is not complete.
- IPC currently provides an authenticated loopback primitive; supervisor/guardian and AdapterHost do not yet route all provider requests through it.
- Approval decision CLI is an operator interface, not a polished approval UI. ACP response mapping is limited to known one-shot allow/reject option kinds; unsupported request shapes fail closed.
- Token storage is hash-only, not a recoverable encrypted credential vault. Provider credentials remain in their supported host-native stores. Credential values are never exported into portable backups; migration to another host requires re-entering credentials through the official authentication flow. Encrypted USB Vault support is not implemented.
- Antigravity ACP cancellation sends the protocol notification but reports unconfirmed to the durable bridge because ACP does not provide a correlated cancellation acknowledgement in this path.

## OAuth for Claude on the web

`serve --public-url https://host` adds a single-owner OAuth 2.1 authorization server (`oauth.py`) next to `/mcp`. Without the option none of its routes exist.

- **Owner approval**: there is no account or standing password. `oauth-code` issues a one-time code (80 bits, 10 minutes, newest only) on the host, and the consent page requires it. The code carries the granted scopes; scopes requested by the client are ignored.
- **Clients**: Dynamic Client Registration only, public clients, and only the callback `https://claude.ai/api/mcp/auth_callback`. Client ID Metadata Documents are not supported because they would make this host fetch client-supplied URLs. Claude Code's loopback callback is not accepted; use a local token there.
- **Tokens**: S256 PKCE is mandatory. Authorization codes last 2 minutes, access tokens 1 hour, refresh tokens 30 days with rotation. Reusing a redeemed code or a rotated refresh token revokes the whole connection. Only SHA-256 digests are stored, in `data/security.sqlite3`.
- **Audience**: tokens are bound to `<public URL>/mcp`. Changing the public URL invalidates existing connections.
- **Separation**: on the public host only OAuth access tokens are accepted, never `token-issue` tokens. Loopback behavior is unchanged. Anonymous loopback access cannot be combined with a public URL, because a tunnel connects from loopback.
- **Tunnel requirements**: terminate TLS and preserve the original `Host` header. If `Host` is rewritten to loopback, the OAuth routes return 404 and only locally issued tokens could authenticate.
- If a refresh response is lost in transit, the client's retry counts as reuse and the connection must be approved again.

## Host credential lifecycle

Install the optional keyring integration before managing remote MCP credentials:

```bash
python -m pip install -e ".[keyring]"
portable-cli-mcp --root ./portable-runtime credential-set docs-token
portable-cli-mcp --root ./portable-runtime credential-status docs-token
portable-cli-mcp --root ./portable-runtime credential-rotate docs-token
portable-cli-mcp --root ./portable-runtime credential-delete docs-token
```

The identifier is the non-secret `auth_ref` used by a Claude remote MCP server entry. The secret is entered through a no-echo interactive TTY prompt (redirected stdin is refused) and is verified against the host keyring after writing. Rotation preserves and verifies the prior value if the new write cannot be confirmed. No command prints or exports the credential value. Credentials are host-bound and intentionally excluded from portable backup/recovery; register them again on each new host.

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

The endpoint intentionally rejects non-loopback bind addresses. Public host names are served only with `--public-url` (see above). A tunnel must terminate behind equivalent authentication and must not be enabled until its lifecycle, origin policy and revocation behavior are implemented and tested.
