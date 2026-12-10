"""LRM access: the Tesco v2/text/ conversation client and its offline transports."""

from .lrm_client import (
    HTTPTransport,
    LRMClient,
    LRMConfig,
    LRMError,
    LRMStats,
    build_tool_instructions,
    parse_tool_calls,
    strip_tool_blocks,
    to_conversation_history,
)
from .transports import ScriptedTransport, SimulatedModel

__all__ = ["HTTPTransport", "LRMClient", "LRMConfig", "LRMError", "LRMStats", "ScriptedTransport",
           "SimulatedModel", "build_tool_instructions", "parse_tool_calls", "strip_tool_blocks",
           "to_conversation_history"]
