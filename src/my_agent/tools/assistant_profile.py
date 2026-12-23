"""助手设定维护工具：更新、查看历史版本、回滚。"""
import json

from my_agent.config import settings
from my_agent.memory.assistant_profile import AssistantProfileStore
from my_agent.tools.base import Tool, ToolContext, ToolResult

UPDATE_ASSISTANT_PROFILE_PARAMETERS = {
    "type": "object",
    "properties": {
        "content": {
            "type": "string",
            "description": (
                "完整的新助手设定，最长 "
                f"{settings.assistant_profile_max_chars} 个字符。"
                "整段替换现有设定；空字符串表示清空。"
            ),
        },
        "reason": {"type": "string", "description": "本次修改的原因（可选）"},
    },
    "required": ["content"],
}

LIST_ASSISTANT_PROFILE_VERSIONS_PARAMETERS = {
    "type": "object",
    "properties": {
        "limit": {
            "type": "integer",
            "default": 10,
            "description": "返回最近多少个版本（1-20）",
        }
    },
}

ROLLBACK_ASSISTANT_PROFILE_PARAMETERS = {
    "type": "object",
    "properties": {
        "version_id": {
            "type": "integer",
            "description": "要恢复到的版本 id（来自 list_assistant_profile_versions）",
        },
        "reason": {"type": "string", "description": "回滚原因（可选）"},
    },
    "required": ["version_id"],
}


def _json(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False)


def build_update_assistant_profile_tool(
    store: AssistantProfileStore,
) -> Tool:
    def handle(args: dict, ctx: ToolContext) -> ToolResult:
        content = str(args.get("content", "")).strip()
        reason = str(args.get("reason", "")).strip()
        max_chars = settings.assistant_profile_max_chars

        if len(content) > max_chars:
            return ToolResult(content=_json({
                "ok": False,
                "error": (
                    f"助手设定超过长度上限：{len(content)}/{max_chars} 字符。"
                    "请压缩后重新调用。"
                ),
                "chars": len(content),
                "max_chars": max_chars,
            }))

        current = store.get_current(ctx.user_id)
        if current is not None and current["content"] == content:
            return ToolResult(content=_json({
                "ok": True,
                "unchanged": True,
                "version_id": current["id"],
                "content": content,
                "chars": len(content),
                "max_chars": max_chars,
            }))

        version = store.add_version(ctx.user_id, content, reason)
        ctx.trace.append({
            "type": "profile",
            "action": "update",
            "user_id": ctx.user_id,
            "version_id": version["id"],
            "previous_version_id": current["id"] if current else None,
            "content": content,
            "reason": reason,
        })
        return ToolResult(content=_json({
            "ok": True,
            "unchanged": False,
            "version_id": version["id"],
            "previous_version_id": current["id"] if current else None,
            "content": content,
            "chars": len(content),
            "max_chars": max_chars,
        }))

    return Tool(
        name="update_assistant_profile",
        description=(
            "维护助手设定（人设、称呼、语气、风格等）。当用户要求以后/长期"
            "保持某种风格，或指出助手当前说话方式不符合期待、缺少某种感觉时调用。"
            "content 是完整的新设定（基于当前设定和最新反馈重新整理，整段替换，"
            "不是追加），最长 "
            f"{settings.assistant_profile_max_chars} 个字符；"
            "传空字符串表示清空。一次性的要求不要写入。"
        ),
        parameters=UPDATE_ASSISTANT_PROFILE_PARAMETERS,
        handler=handle,
    )


def build_list_assistant_profile_versions_tool(
    store: AssistantProfileStore,
) -> Tool:
    def handle(args: dict, ctx: ToolContext) -> ToolResult:
        try:
            limit = int(args.get("limit", 10))
        except (TypeError, ValueError):
            limit = 10
        limit = max(1, min(limit, 20))

        versions = store.list_versions(ctx.user_id, limit)
        current_id = versions[0]["id"] if versions else None
        ctx.trace.append({
            "type": "profile",
            "action": "list",
            "user_id": ctx.user_id,
            "version_ids": [v["id"] for v in versions],
        })
        return ToolResult(content=_json({
            "ok": True,
            "current_version_id": current_id,
            "versions": [
                {**version, "is_current": version["id"] == current_id}
                for version in versions
            ],
        }))

    return Tool(
        name="list_assistant_profile_versions",
        description=(
            "查看用户助手设定的历史版本（最新在前）。"
            "当用户想查看历史版本或想回退但不确定版本 id 时调用。"
        ),
        parameters=LIST_ASSISTANT_PROFILE_VERSIONS_PARAMETERS,
        handler=handle,
    )


def build_rollback_assistant_profile_tool(
    store: AssistantProfileStore,
) -> Tool:
    def handle(args: dict, ctx: ToolContext) -> ToolResult:
        try:
            version_id = int(args["version_id"])
        except (KeyError, TypeError, ValueError):
            return ToolResult(content=_json({
                "ok": False,
                "error": "version_id 必须是整数。",
            }))

        target = store.get_version(ctx.user_id, version_id)
        if target is None:
            return ToolResult(content=_json({
                "ok": False,
                "error": f"版本 v{version_id} 不存在。",
            }))

        current = store.get_current(ctx.user_id)
        if current is not None and current["id"] == target["id"]:
            return ToolResult(content=_json({
                "ok": True,
                "unchanged": True,
                "version_id": current["id"],
                "content": current["content"],
            }))

        reason = str(args.get("reason", "")).strip() or f"rollback to v{version_id}"
        version = store.rollback(ctx.user_id, version_id, reason)
        ctx.trace.append({
            "type": "profile",
            "action": "rollback",
            "user_id": ctx.user_id,
            "version_id": version["id"],
            "restored_from": version_id,
            "content": version["content"],
            "reason": reason,
        })
        return ToolResult(content=_json({
            "ok": True,
            "unchanged": False,
            "version_id": version["id"],
            "restored_from": version_id,
            "content": version["content"],
            "reason": reason,
        }))

    return Tool(
        name="rollback_assistant_profile",
        description=(
            "把助手设定恢复到某个历史版本。会新增一条内容相同的新版本，"
            "不会删除历史版本。先用 list_assistant_profile_versions 找到 version_id。"
        ),
        parameters=ROLLBACK_ASSISTANT_PROFILE_PARAMETERS,
        handler=handle,
    )
