"""Shared contract of ``session.send`` so every provider looks the same to MCP clients."""
from __future__ import annotations

from typing import Any, Mapping

from ..adapter import AdapterResult


# Claude on the web accepts about 150,000 characters per tool result. This also
# keeps the result inside the 1 MB IPC frame and ledger event limits.
MAX_TEXT_CHARS = 140_000
_MAX_ACTIVITY_CHARS = 200


def activity_line(text: str) -> str:
    """One bounded line about what a running task is doing."""
    line = " ".join(text.split())
    return line if len(line) <= _MAX_ACTIVITY_CHARS else line[:_MAX_ACTIVITY_CHARS] + "…"


SEND_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "prompt": {
            "type": "string", "minLength": 1, "maxLength": 200_000,
            "description": "Complete, self-contained instructions for the agent.",
        },
    },
    "required": ["prompt"],
    "additionalProperties": False,
}

SEND_LIMITATIONS = (
    "Continuing a conversation needs session.resume, which is verified separately",
    "Only a prompt round trip is verified, not tool use, permissions or cancellation",
)


def send_description(agent: str) -> str:
    return (
        f"Send one task to the local {agent} CLI agent and return its final answer. "
        "The agent works on the user's computer and can use its own tools there, such as reading and editing "
        "files, running commands and searching the web. It does not see this chat, so include all needed "
        "context in the prompt."
    )


def send_result(
    request_id: str, text: str, session_id: str | None, *, error: str | None = None,
    details: Mapping[str, Any] | None = None, usage: Mapping[str, Any] | None = None,
) -> AdapterResult:
    payload: dict[str, Any] = {
        "text": text[:MAX_TEXT_CHARS], "truncated": len(text) > MAX_TEXT_CHARS,
        **{key: value for key, value in (details or {}).items() if value is not None},
    }
    if error is not None:
        payload["error"] = error
    return AdapterResult(
        request_id, "completed" if error is None else "failed", payload, session_id, dict(usage or {})
    )
