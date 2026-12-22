# P0 JSON-RPC and worker-recovery hardening (2026-12-22)

## MCP HTTP parser

This batch adds strict parsing before protocol dispatch:
- HTTP/1.1 request-line enforcement;
- bounded header count, per-line size and aggregate header bytes;
- rejection of malformed, folded, control-character and case-insensitive duplicate headers;
- JSON object duplicate-member rejection;
- rejection of non-standard JSON constants (NaN and infinities);
- JSON-RPC method, params and request-ID shape checks;
- explicit rejection of a present `id: null`, rather than confusing it with an absent notification ID.

The implementation keeps the existing MCP protocol profiles and tool-only capability surface. It does not add Resources, Prompts, Sampling or Elicitation.

## Worker process recovery

A supervisor integration test now kills a running worker process and verifies:
- Guardian reports the failed generation;
- Supervisor performs its bounded restart;
- the replacement completes readiness with a different generation identity;
- the restart counter advances exactly once;
- the replacement PID differs from the failed process.

This complements the existing authenticated IPC stale-generation fencing and stream cleanup tests. It does not prove a live Claude/Antigravity authenticated provider's recovery semantics; that remains a dedicated-host acceptance check.

## CI and operational boundary

Required hosted CI remains Ubuntu and Windows, Python 3.11/3.12/3.13, plus Claude SDK contract and MCP conformance jobs. macOS is unsupported and excluded.

CI can verify synthetic process restart, strict parser behavior and protocol regressions. Dedicated authenticated provider hosts are still required for live CLI crash/restart, abrupt host shutdown, and physical USB removal/safe-eject tests.
