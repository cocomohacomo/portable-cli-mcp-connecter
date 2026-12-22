# Native Provider Adapters Stage v0.1

## Scope

This stage introduces the first provider-native adapter implementations behind the existing
NativeAdapter contract. It does not claim full feature parity or expose an MCP transport.

## Claude Code

- Uses the official `claude-agent-sdk` Python package through its public
  `ClaudeSDKClient` API.
- SDK dependency is optional: install with `pip install -e ".[claude]"`.
- Uses the bidirectional client for stateful prompt submission, streamed SDK messages,
  and cooperative interruption.
- SDK import/connectivity does not automatically mark every feature available.
  Capability entries remain `unknown` until operation-specific behavioral tests pass.
- Session resume and hook configuration pass-through are implemented as initial paths.
  Session listing/fork, SDK-native permission callback results, custom tool lifecycle,
  and dynamic model/permission controls are not yet wired.

## Antigravity

- Starts the official `agy acp` subprocess and performs the ACP `initialize` handshake.
- Implements JSON-RPC line framing, request correlation, bounded notification buffering,
  request timeouts, and process shutdown escalation.
- Initial operation handlers cover session creation/list/load/fork, model/mode setting,
  and prompt event streaming.
- Agent-originated permission requests are cancelled rather than auto-approved until the
  Approval Bridge exists. This is intentionally fail-closed.
- ACP notifications are demultiplexed by session and queued with bounded backpressure.
  Prompt completion waits for the dispatcher to drain prior notifications.
- ACP cancellation sends the protocol notification but remains an unconfirmed outcome in
  the durable bridge until an explicit provider completion signal is observed.
- File-system RPC, terminal RPC, elicitation, and complete session/update event translation remain incomplete.

## Verification policy

The adapter manifests intentionally report all provider capabilities as `unknown`.
A successful process start or protocol handshake proves connectivity, not that every
advertised provider operation behaves correctly. The Gateway must continue to reject
unknown/partial operations.

## Security notes

- No credentials are copied, exported, or persisted by these adapters.
- Antigravity authentication is delegated to the CLI's supported local authentication flow.
- Permission requests are never implicitly approved.
- ACP stderr is not returned to MCP clients or persisted as raw event content.
- Provider commands are launched with argv arrays and never through a shell.


## Security and orchestration integration

- Antigravity permission requests can be passed to the durable ApprovalBroker. Until an
  operator explicitly decides, the adapter does not grant the permission. Only supported
  one-shot ACP option kinds are mapped; unknown option shapes are cancelled.
- Provider adapters are still not auto-registered by Runtime configuration. The IPC
  primitive and HTTP gateway are present, but process-isolated provider routing remains
  a subsequent integration stage.


## Provider parity batch A

### Claude Agent SDK

- The adapter now builds one shared SDK options object for new and resumed sessions.
- Portable runtime options can configure MCP server definitions, tool grants/exclusions, setting-source isolation, and strict MCP configuration.
- SDK `can_use_tool` permission callbacks are connected to the durable ApprovalBroker. The adapter uses the SDK's public permission result types and denies when no explicit approval is received before expiry.
- The SDK's `allowed_tools` option is not a strict allowlist. It adds tools to the automatically permitted set; `disallowed_tools` is the explicit block list.
- Default `setting_sources=[]` prevents ambient user/project settings from being loaded. MCP configuration is strict by default.
- MCP server environment blocks and credential-like fields are rejected from portable JSON configuration. Secrets must remain host-managed.
- HookMatcher callbacks can be supplied by in-process adapter users. Arbitrary Python callback objects are not serialized from portable JSON worker configuration and remain an integration boundary.

### Antigravity ACP

- The client negotiates ACP v1 and advertises its filesystem read/write capabilities. It answers `fs/read_text_file` and `fs/write_text_file` requests using absolute paths confined to the current session's workspace root. New-session working directories must themselves be inside the configured workspace root.
- ACP v2 removes these client-side filesystem methods; this adapter deliberately pins protocol v1 and does not claim v2 support.
- File reads and writes are UTF-8 and limited to 2 MiB. Writes require an explicit ApprovalBroker decision and use fsync plus atomic replacement.
- Approval records contain the workspace path, content hash, and byte count, not file contents.
- Workspace path traversal and symlink escapes are rejected. Filesystem failures are returned as JSON-RPC errors rather than successful results containing error-shaped data.
- ACP terminal lifecycle, file-diff semantics, and complete session/update translation remain unavailable. Their capability status must stay UNKNOWN until protocol-specific handlers and behavioral tests exist.

### Verification status

- Fake-provider tests cover SDK permission allow/deny, SDK option forwarding, ACP workspace read/write, line slicing, size bounds, path escape rejection, and denied writes.
- Live provider validation still requires a locally installed Claude Agent SDK and an authenticated Antigravity CLI. Fake-provider tests do not establish complete feature parity.
