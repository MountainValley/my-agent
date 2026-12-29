from my_agent.memory.assistant_profile import AssistantProfileStore
from my_agent.memory.embedder import Embedder
from my_agent.memory.store import MemoryStore
from my_agent.tools.assistant_profile import (
    build_list_assistant_profile_versions_tool,
    build_rollback_assistant_profile_tool,
    build_update_assistant_profile_tool,
)
from my_agent.tools.base import Tool, ToolContext, ToolFailure, ToolResult
from my_agent.tools.memory import (
    build_correct_memory_tool,
    build_respond_to_user_tool,
    build_search_memory_tool,
)
from my_agent.tools.registry import ToolRegistry


def build_default_registry(
    embedder: Embedder,
    store: MemoryStore,
    profile_store: AssistantProfileStore,
) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(build_search_memory_tool(embedder, store))
    registry.register(build_correct_memory_tool(embedder, store))
    registry.register(build_respond_to_user_tool())
    registry.register(build_update_assistant_profile_tool(profile_store))
    registry.register(build_list_assistant_profile_versions_tool(profile_store))
    registry.register(build_rollback_assistant_profile_tool(profile_store))
    return registry


__all__ = [
    "Tool",
    "ToolContext",
    "ToolFailure",
    "ToolRegistry",
    "ToolResult",
    "build_correct_memory_tool",
    "build_default_registry",
    "build_list_assistant_profile_versions_tool",
    "build_respond_to_user_tool",
    "build_rollback_assistant_profile_tool",
    "build_search_memory_tool",
    "build_update_assistant_profile_tool",
]
