# P0 acceptance hardening batch (2026-12-22)

## Scope

This batch closes the automated acceptance gaps that can be validated in hosted
Windows/Linux CI without claiming access to a user's installed CLI credentials
or physical USB hardware.

## P0-1: process lifecycle

The Windows implementation remains fail-closed: CREATE_SUSPENDED, Job Object
assignment with kill-on-close, then primary-thread resume. The Windows CI suite
already exercises pre-resume non-execution, descendant-tree termination, and
abrupt Guardian termination. The new batch does not relabel synthetic workers
as authenticated Claude/Antigravity installations.

Still external: run the same fault injection with each provider CLI installed
and authenticated on a dedicated Windows host, and test actual host shutdown.
These tests require host-specific credentials and a controlled machine; CI
cannot safely fabricate that evidence.

## P0-2: HTTP hostile-input regression coverage

Added focused negative tests for:
- ambiguous Transfer-Encoding plus Content-Length;
- malformed chunk-size and chunk terminator;
- oversized chunked request bodies and malformed trailers;
- x-mcp-header annotations outside supported object-property paths;
- case-insensitive duplicate custom-header declarations;
- absent/null, mismatched and malformed Base64 custom-header values.

The gateway intentionally remains tools-only. Resources, prompts, sampling and
elicitation are not advertised and are not silently claimed as implemented.

## P0-3: sustained worker RPC load

Added a 160-request concurrent invoke load test through the authenticated worker
proxy, with bounded client concurrency, unique request correlation, result
completeness, adapter quiescence and post-load health checks.

Added a stream-admission saturation test proving that the configured two-stream
limit blocks a third stream, then admits it after a slot is released, with no
stream-slot leak after cleanup.

These are deterministic CI load tests, not a substitute for long-duration
provider-specific soak testing or a real provider crash/restart drill.

## Acceptance boundary

Required CI remains Ubuntu and Windows on Python 3.11, 3.12 and 3.13, plus the
official targeted MCP conformance jobs. macOS is unsupported and excluded.
A successful CI run proves the synthetic and protocol regression tests only.
Authenticated provider installations, host shutdown, USB removal and safe
eject remain explicit operational acceptance checks.
