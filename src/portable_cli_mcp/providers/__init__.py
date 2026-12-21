"""Provider detection and adapters for supported native CLI agents."""

from .antigravity_acp import AntigravityACPAdapter, ACPStdioClient
from .claude_sdk import ClaudeAgentSDKAdapter

__all__ = ["AntigravityACPAdapter", "ACPStdioClient", "ClaudeAgentSDKAdapter"]
