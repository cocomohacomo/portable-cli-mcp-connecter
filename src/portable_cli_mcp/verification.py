"""Behavioral probes that decide whether a capability may be published.

A probe performs the real operation and checks its observable outcome. A
capability without a probe here cannot be verified and therefore stays hidden.
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Awaitable, Callable

from .adapter import AdapterRequest, AdapterResult


Invoke = Callable[[AdapterRequest], Awaitable[AdapterResult]]


@dataclass(frozen=True, slots=True)
class VerificationResult:
    provider_id: str
    capability_id: str
    verified: bool
    detail: str


async def _probe_session_send(invoke: Invoke, timeout_seconds: float) -> tuple[bool, str]:
    # The joined code never appears in the prompt, so an echo cannot pass.
    first, second = secrets.token_hex(4), secrets.token_hex(4)
    result = await invoke(AdapterRequest(
        request_id="verify-" + secrets.token_hex(12),
        operation="session.send",
        payload={"prompt": (
            "Connection test. Do not use any tools. Join these two codes into one string "
            f"with nothing between them and reply with only that string: {first} {second}"
        )},
        timeout_seconds=timeout_seconds,
    ))
    text = str(result.payload.get("text") or "")
    if result.status != "completed":
        reason = result.payload.get("error") or result.status
        return False, f"provider reported failure ({reason}): {text[:300]}"
    if first + second not in text:
        return False, "the reply did not contain the expected answer"
    return True, "prompt round trip returned the expected answer"


PROBES: dict[str, Callable[[Invoke, float], Awaitable[tuple[bool, str]]]] = {
    "session.send": _probe_session_send,
}
