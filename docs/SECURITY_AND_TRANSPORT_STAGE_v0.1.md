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
- Antigravity cancellation is reported as confirmed only when the turn has ended, or when the agent acknowledged `session/close`, which must end the work of that session. Otherwise the run is recorded as unknown.

## OAuth for Claude on the web

`serve --public-url https://host` adds a single-owner OAuth 2.1 authorization server (`oauth.py`) next to `/mcp`. Without the option none of its routes exist.

- **Owner approval**: there is no account or standing password. `oauth-code` (or the button in the start/stop window) issues a one-time code (80 bits, 10 minutes, newest only) on the host, and the consent page requires it. The code carries the granted scopes; scopes requested by the client are ignored.
- **Clients**: Dynamic Client Registration only, public clients, and only the callback `https://claude.ai/api/mcp/auth_callback`. Client ID Metadata Documents are not supported because they would make this host fetch client-supplied URLs. Claude Code's loopback callback is not accepted; use a local token there.
- **Tokens**: S256 PKCE is mandatory. Authorization codes last 2 minutes, access tokens 1 hour, refresh tokens 30 days with rotation. Reusing a redeemed code or a rotated refresh token revokes the whole connection. Only SHA-256 digests are stored, in `data/security.sqlite3`.
- **Audience**: tokens are bound to `<public URL>/mcp`. Changing the public URL invalidates existing connections.
- **Separation**: on the public host only OAuth access tokens are accepted, never `token-issue` tokens. Loopback behavior is unchanged. Anonymous loopback access cannot be combined with a public URL, because a tunnel connects from loopback.
- **Tunnel requirements**: terminate TLS and preserve the original `Host` header. If `Host` is rewritten to loopback, the OAuth routes return 404 and only locally issued tokens could authenticate.
- If a refresh response is lost in transit, the client's retry counts as reuse and the connection must be approved again.

## ngrok tunnel

`serve --tunnel` runs the ngrok agent described by `tunnel` in `config/runtime.json` (`tunnel.py`).

- **Order**: the agent starts after the server listens and stops before it closes. `serving` is printed only after the public URL has returned this server's own OAuth metadata, which also proves that `Host` is preserved. If the agent is lost after three restarts, `serve` stops with an error.
- **Process**: the agent runs under the Guardian, so it ends with this process even after a crash.
- **Authtoken**: stays in ngrok's configuration file on the host. It is not accepted in `runtime.json`, and errors quote only the `ERR_NGROK_*` code because ngrok's log can contain it. The log is kept in a host temporary directory and deleted on stop.
- **Inspector**: ngrok's local web page and request database are disabled, since they would expose access tokens and prompts.
- **Limits**: public requests without a valid access token are limited to 30 per minute per client address and 300 in total. Requests with a valid token are not limited by this. ngrok still counts rejected requests towards its monthly quota.
- **Origin**: the public host accepts no `Origin`, its own origin, or `https://claude.ai`.

## Long runs

A Claude chat ends a tool call after 240 seconds, and a Claude Code session was seen to end one after 60. `session.send` therefore waits 45 seconds at most, then returns a `run_id` while the run continues. `run.result` reads the ledger, needs the same scope as `session.send`, and never calls the provider. At most 8 runs are active at once, four per provider; each Claude run has its own CLI process, and turns of one conversation never overlap.

### Following a run from the caller

- `run.result`, `run.list`, `run.cancel` and `approval.decide` need the `session.send` scope of the same provider. They never start provider work.
- `approval.decide` lets the connected client answer approval requests. The owner chose this on 2026-12-23; `"remote_approvals": false` keeps decisions on the host. The call must repeat the exact action, so a client that asks its user before each call shows what would run. The server cannot prove that a person decided: a client set to allow this tool automatically removes that check.
- `AskUserQuestion` is refused with the hint to end the turn with the question; the caller can answer by continuing the conversation.
- MCP sessions survive a restart. Only a digest of the session ID, its owner and the protocol version are stored, for 30 days after the last use.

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

The endpoint intentionally rejects non-loopback bind addresses. Public host names are served only with `--public-url` (see above). A tunnel not started by `serve --tunnel` must preserve `Host` and terminate TLS.
