"""工具的基础抽象：一个工具 = 给 LLM 的 schema + 本地执行函数。"""
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4


@dataclass
class ToolContext:
    """一次 chat 调用内共享的上下文。"""

    user_id: str
    trace: list[dict]
    message: str = ""
    request_ids: dict[str, UUID] = field(default_factory=dict)
    prior_user_messages: tuple[str, ...] = ()
    submission_id: UUID = field(default_factory=uuid4)
    commits: list[dict] = field(default_factory=list)

    def commit(self, step: dict):
        """只记录执行器已确认的副作用。保留摘要，不复制业务行或 SQL。"""
        step["committed"] = True
        if step not in self.commits:
            self.commits.append(step)


@dataclass(frozen=True)
class ToolFailure:
    """工具为可修正错误提供稳定的操作目标、错误码及可安全交付的失败说明。"""

    target: str
    code: str
    answer: str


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
    failure: ToolFailure | None = None


ToolHandler = Callable[[dict[str, Any], ToolContext], ToolResult]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler
    # 仅决定是否向后续对话回放中间调用及其结果，不影响当轮上下文和调试记录。
    replay_intermediate: bool = True

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }
