# P0 Worker RPC soak and live-provider recovery (2026-12-22)

## Automated synthetic-worker soak

The existing 512-request concurrency check verifies a finite burst. This batch
adds a sustained authenticated IPC soak with concurrent invoke loops and
periodic health probes. It checks that every generated request ID is unique,
every result matches its request, adapter completion count matches the unique
request count, no invocation remains active, and the worker remains ready.

The normal Ubuntu/Windows test matrix runs a bounded six-second soak smoke test.
A dedicated host can run a longer synthetic soak after installing the project:

```powershell
python tests/run_worker_rpc_soak.py --duration-seconds 300 --concurrency 16
```

The runner prints JSON metrics including completed requests, throughput,
p50/p95/p99 RPC latency, health probe count and maximum adapter concurrency.
Duration is bounded to one hour and concurrency to 32. This test uses a
synthetic adapter with a small fixed delay. It is not a Claude or Antigravity
performance claim and does not exercise provider billing or authentication.

## Dedicated-host authenticated provider recovery

The following acceptance remains separate from hosted CI:

1. Use a dedicated Windows or Ubuntu host with the supported Claude CLI and/or
   Antigravity CLI installed and authenticated through its official login flow.
2. Start the portable runtime with the corresponding provider enabled. Confirm
   the native handshake and verify that only behaviorally verified capabilities
   become AVAILABLE.
3. Issue multiple read-only MCP tool calls and retain request IDs, worker
   generation IDs, provider run states and timestamps.
4. Terminate the provider worker process under Guardian fault injection while
   requests are active. Do not replay interrupted non-idempotent requests.
5. Verify affected in-flight ledger runs become UNKNOWN, old-generation RPC
   messages are rejected, a replacement worker receives a new generation ID,
   and new requests succeed only after the replacement is attached.
6. Repeat with a clean host shutdown and verify no provider descendants remain.
7. Record OS, CLI/provider version, authentication method (never credentials),
   run IDs, generation IDs, restart count, errors, recovery time and process
   tree evidence. Redact tokens, prompts and provider output before archiving.

A synthetic soak passing CI does not close this dedicated-host gate. Never
simulate provider authentication by copying host keychain secrets or placing
credentials in argv/environment variables.
