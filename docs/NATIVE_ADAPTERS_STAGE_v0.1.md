# Native Provider Adapters Stage v0.1

## Scope

The native adapters use the official Claude Agent SDK and Antigravity ACP interfaces. This document distinguishes implemented protocol paths from unverified feature parity. A provider handshake is not evidence that all operations work.

## Claude Code / Agent SDK

- Uses the optional official Python package through the public bidirectional ClaudeSDKClient API. The supported minimum is claude-agent-sdk 0.1.81, which includes the strict MCP configuration option required for isolation.
- Session lifecycle helpers include list, metadata, transcript messages, fork, delete, rename, tag, subagent list and subagent transcript.
- Live session controls include permission-mode change, model change, context usage, file rewind and background task stop.
- MCP controls include status, toggle and reconnect. Remote MCP credentials use a non-secret `auth_ref` in portable config and resolve from the host OS keyring at connection time. The secret is injected into SDK in-memory headers only; missing entries or unavailable trusted keyring backends fail closed.
- SDK can-use-tool is wired to the shared durable ApprovalBroker. A permission request is persisted with provider/request correlation and redacted details. Missing broker, timeout or deny means PermissionResultDeny.
- Declarative PreToolUse deny rules are converted to SDK HookMatcher callbacks. Arbitrary Python callbacks are never accepted from portable JSON config.
- `setting_sources` is always passed explicitly (default `[]`) and `strict_mcp_config=True` is always enabled, preventing ambient host settings and undeclared host MCP servers from entering a portable session.
- bypassPermissions is rejected. Remote MCP authentication is supported only through non-secret `auth_ref` references; raw headers, environment blocks, URL userinfo, and embedded secrets are rejected. The optional `keyring` extra is required when using `auth_ref`. Trusted host stores are limited to Windows Credential Manager and Linux Secret Service/KWallet; macOS is unsupported.
- Native custom tool registration, full hook event coverage, settings mutation APIs beyond the exposed public controls, and live CLI authentication tests remain open.

Install the optional SDK dependency with:

```bash
python -m pip install -e ".[claude]"
```

For remote MCP credentials resolved from the host OS secure store, install the additional keyring extra:

```bash
python -m pip install -e ".[claude,keyring]"
```

## Google Antigravity / ACP

- Starts the official `agy acp` process, performs initialize, and retains negotiated agent capabilities.
- Implements session create/list/load/fork/resume/close/delete/set-title and prompt streaming. Optional session methods fail closed unless advertised by the agent.
- Advertises ACP filesystem and terminal client capabilities because the corresponding client request handlers are implemented.
- `fs/read_text_file` is workspace-confined and bounded to 4 MiB based on the actual bytes read, not only a pre-read file-size check. `fs/write_text_file` is workspace-confined, bounded to 2 MiB, approval-gated and atomically replaced.
- `terminal/create` is argv-based (no shell), workspace-cwd confined, approval-gated, and uses a filtered environment. Output is bounded to 1 MiB. Approval records redact secret-like arguments and retain an argument digest rather than an unredacted command-line copy. Output, wait, kill and release methods are implemented; wait is capped at 300 seconds.
- `session/request_permission` maps durable operator decisions to ACP allow_once/reject_once choices. Unknown option shapes are cancelled.
- Form `elicitation/create` can return structured content supplied with `approval-decide --decision-json`; basic required/type/enum checks run before accepting. URL elicitation is declined until a safe browser/user-interaction bridge exists.
- ACP `$/cancel_request` cancels the pending client-side request and returns the protocol-specific cancellation response. Prompt cancellation still reports UNKNOWN to the durable bridge because notification delivery is not a completion acknowledgement.
- Worker descendants are contained by the Guardian/Windows Job Object or POSIX process group boundary.

## Approval workflow

List pending decisions:

```bash
portable-cli-mcp --root ./portable-runtime approval-list
```

Approve or deny a tool/terminal/write permission:

```bash
portable-cli-mcp --root ./portable-runtime approval-decide APPROVAL_ID --allow
portable-cli-mcp --root ./portable-runtime approval-decide APPROVAL_ID
```

Approve an ACP form elicitation with structured values:

```bash
portable-cli-mcp --root ./portable-runtime approval-decide APPROVAL_ID --allow --decision-json '{"content":{"name":"Ada"}}'
```

The content must satisfy the basic schema checks. If values are absent or invalid, the elicitation is declined. Do not place secrets in approval details.

## Verification policy

- Adapter manifests remain UNKNOWN until operation-specific behavioral probes pass.
- Fake SDK/ACP tests verify public-method mapping, approval behavior, path boundaries, terminal lifecycle, and cancellation semantics.
- No authenticated live-provider tests have been performed in CI.
- CI success is not proof of subscription entitlement, live CLI compatibility, filesystem durability on USB, or full CLI/TUI feature parity.

## Security invariants

- No OS keychain scraping, credential export, or copying of host keyring files.
- No embedded credentials in portable worker config.
- No shell-string execution for ACP terminal requests.
- No automatic approval on timeout, missing approval broker, unsupported option, or client disconnect.
- Unconfirmed cancellation or provider outcome remains UNKNOWN, never auto-replayed.
