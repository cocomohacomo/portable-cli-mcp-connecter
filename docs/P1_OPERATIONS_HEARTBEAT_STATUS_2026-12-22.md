# P1 operations heartbeat and status registry (2026-12-22)

## Runtime heartbeat

Runtime publishes an atomic JSON status snapshot under the configured data
directory as `runtime-status.json`. The snapshot contains only an instance ID,
PID, monotonic sequence number, wall-clock heartbeat timestamp, lifecycle state
and the redacted health report. It never contains IPC secrets, bearer tokens,
credentials, prompts or provider output.

Writes use a same-directory temporary file, flush/fsync, atomic replace and
POSIX directory fsync where supported. The file is owner-only (0600) on POSIX.
Readers reject malformed, oversized, unsupported-version and non-finite
heartbeat data. The registry is advisory and does not infer liveness from a PID.

Runtime emits a starting snapshot, refreshes the heartbeat every second,
publishes stopping before shutdown and publishes stopped/degraded after cleanup.
The default lease is five seconds.

## Cross-process status

`portable-cli-mcp status` reads the shared registry rather than inspecting a
new, unstarted Supervisor instance. A fresh snapshot returns the last health
report and its instance/heartbeat metadata. An expired lease is reported as
stale and not ready. Missing or invalid state is reported as not_running.

## Acceptance

- Runtime tests verify heartbeat sequence advancement and visibility from a
  second process object that cannot acquire the active instance lock.
- Registry tests cover atomic snapshots, freshness expiry, sensitive-field
  redaction, malformed/oversized input rejection and POSIX file permissions.
- CI validates Windows and Ubuntu Python 3.11/3.12/3.13.
- macOS remains unsupported and excluded.
- A five-second lease is a local operational signal, not a distributed
  consensus protocol or proof that a provider process is responsive. Provider
  health remains part of the published runtime health report.
