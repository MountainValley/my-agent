"""工具的基础抽象：一个工具 = 给 LLM 的 schema + 本地执行函数。"""
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolContext:
    """一次 chat 调用内共享的上下文。"""

    user_id: str
    trace: list[dict]


@dataclass
class ToolResult:
    """工具执行结果。

    content 会作为对应 tool_call 的 tool message 原样回传给 LLM。
    final=True 表示该工具可以结束本轮对话；data 里需要带 answer，
    也可以带 memory_save（待写入的原子事实列表）。
    """

    content: str
    final: bool = False
    data: dict[str, Any] = field(default_factory=dict)


ToolHandler = Callable[[dict[str, Any], ToolContext], ToolResult]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }
