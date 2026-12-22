# P0 property-based MCP fuzz campaign (2026-12-22)

## Scope

This batch upgrades deterministic seed-only schema/header checks into
property-based testing with Hypothesis. Tests exercise arbitrary nested
property paths, safe integer bounds, boolean and string header matching,
duplicate JSON object members at generated nested keys, UTF-8 Base64 sentinels,
and invalid HTTP header tokens.

Generators are deterministic in CI (derandomize=True) and bounded by
per-property example counts so Windows and Ubuntu jobs remain predictable.
The committed JSONL regression corpus is replayed on every run; discovered
failures should be minimized by Hypothesis and promoted to this file as
named permanent cases.

## Test dependency and CI

Hypothesis is isolated in the optional test dependency group. The Ubuntu
and Windows unit-test matrix installs the test extra; runtime and provider
dependencies remain unchanged. MCP conformance and Claude SDK contract jobs
do not need the fuzzing dependency.

## Acceptance boundary

- All generated properties and committed corpus cases pass on Ubuntu and
  Windows with Python 3.11, 3.12 and 3.13.
- Fuzz tests have fixed upper bounds and do not make network calls.
- macOS remains unsupported and is not added to CI.
- This campaign does not claim exhaustive JSON Schema conformance. Full
  protocol-schema matrix coverage and sustained fuzz/soak remain follow-up work.
