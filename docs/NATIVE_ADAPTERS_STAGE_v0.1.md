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
- Session listing/resume/fork, hook registration, native permission forwarding,
  custom tool lifecycle, and dynamic model/permission controls are not yet wired.

## Antigravity

- Starts the official `agy acp` subprocess and performs the ACP `initialize` handshake.
- Implements JSON-RPC line framing, request correlation, bounded notification buffering,
  request timeouts, and process shutdown escalation.
- Initial operation handlers cover session creation/list/load/fork, model/mode setting,
  and prompt event streaming.
- Agent-originated permission requests are cancelled rather than auto-approved until the
  Approval Bridge exists. This is intentionally fail-closed.
- ACP cancellation, concurrent prompt routing, file-system RPC, terminal RPC, elicitation,
  and complete session/update event translation remain incomplete.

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
