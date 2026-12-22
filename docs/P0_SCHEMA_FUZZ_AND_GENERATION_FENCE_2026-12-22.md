# P0 schema fuzz and worker generation fencing (2026-12-22)

## MCP schema and header boundaries

Added a deterministic, seeded boundary corpus covering:
- nested property paths at variable depth;
- rejection of annotations at the root, array items, `oneOf`, `allOf` and `additionalProperties` locations;
- invalid HTTP header names and unsupported annotated scalar types;
- boolean and unsafe-integer schema bounds;
- string, integer and boolean custom-header value matching;
- UTF-8 values carried through the required Base64 sentinel;
- recursively duplicated JSON object members.

The corpus is reproducible in CI and does not rely on nondeterministic random fuzzing. A separate property-based campaign with corpus persistence remains future work.

## Worker generation fencing and load

Added an integration case that starts a worker, records its identity, stops it, starts a replacement, and attempts to use the old identity against the new authenticated endpoint. The replacement must reject the stale generation.

Expanded the authenticated worker RPC concurrency test from 160 to 512 requests, with bounded client concurrency and exact response multiplicity checks. This is a larger deterministic load sample, not a long-duration soak or real-provider throughput claim.

## Acceptance boundary

CI still validates Ubuntu and Windows with Python 3.11/3.12/3.13, Claude SDK contract jobs and MCP conformance. macOS remains unsupported.

Dedicated-host acceptance remains necessary for authenticated Claude/Antigravity crash recovery, real host shutdown, and physical USB removal/safe eject.
