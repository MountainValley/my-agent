"""记忆相关的工具：search_memory、correct_memory 与 respond_to_user。"""
import json
from uuid import uuid4

from qdrant_client.models import PointStruct

from my_agent.config import settings
from my_agent.memory.embedder import Embedder
from my_agent.memory.store import MemoryStore, build_payload
from my_agent.tools.base import Tool, ToolContext, ToolResult

SEARCH_MEMORY_PARAMETERS = {
    "type": "object",
    "properties": {
        "queries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索文本"},
                    "topK": {"type": "integer", "default": 5},
                    "include_superseded": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "是否包含已被更正的旧记忆。默认 false，只返回当前有效记忆；"
                            "只有用户明确想看更正历史时才设为 true。"
                        ),
                    },
                },
                "required": ["query"],
            },
        }
    },
    "required": ["queries"],
}

RESPOND_TO_USER_PARAMETERS = {
    "type": "object",
    "properties": {
        "answer": {"type": "string", "description": "对用户说的话"},
        "memory_save": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "原子事实列表。只包含本轮对话中新出现、尚未被"
                "历史 memory_save 覆盖的信息。无新信息时传空数组。"
            ),
        },
    },
    "required": ["answer"],
}

CORRECT_MEMORY_PARAMETERS = {
    "type": "object",
    "properties": {
        "supersedes": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "要更正的记忆 id（来自 search_memory 的结果），可传多个。"
            ),
        },
        "content": {
            "type": "string",
            "description": "更正后的完整、自包含的新事实",
        },
        "reason": {
            "type": "string",
            "description": "用户给出的更正原因（可选）",
        },
    },
    "required": ["supersedes", "content"],
}


def build_search_memory_tool(embedder: Embedder, store: MemoryStore) -> Tool:
    def handle(args: dict, ctx: ToolContext) -> ToolResult:
        results = _run_searches(embedder, store, ctx, args["queries"])
        return ToolResult(content=json.dumps(results, ensure_ascii=False))

    return Tool(
        name="search_memory",
        description=(
            "检索用户的历史记忆。当回答需要依赖用户偏好、过往事件、"
            "承诺、身份事实等历史信息时调用；用户问你在担心什么、你怎么看，"
            "或你要表达关心、评价、建议前，也应先检索用户近况。"
            "结果里的 id 可用于更正记忆。"
        ),
        parameters=SEARCH_MEMORY_PARAMETERS,
        handler=handle,
    )


def build_correct_memory_tool(embedder: Embedder, store: MemoryStore) -> Tool:
    def handle(args: dict, ctx: ToolContext) -> ToolResult:
        result = _correct_memory(embedder, store, ctx, args)
        return ToolResult(content=json.dumps(result, ensure_ascii=False))

    return Tool(
        name="correct_memory",
        description=(
            "更正已有记忆。当用户指出之前记住的信息有误，或给出更新的情况"
            "（搬家、换工作、改口等）时调用。先用 search_memory 找到要更正的"
            "记忆 id。旧记忆不会被删除，而是标记为已被更正，新事实优先级更高。"
            "不要把它当成普通的新增事实。"
        ),
        parameters=CORRECT_MEMORY_PARAMETERS,
        handler=handle,
    )


def build_respond_to_user_tool() -> Tool:
    def handle(args: dict, ctx: ToolContext) -> ToolResult:
        return ToolResult(
            content="回答已展示给用户。",
            final=True,
            data={
                "answer": args["answer"],
                "memory_save": args.get("memory_save", []),
            },
        )

    return Tool(
        name="respond_to_user",
        description=(
            "向用户给出最终回答。同时可以附带 0 到多条值得长期记住的原子事实。"
        ),
        parameters=RESPOND_TO_USER_PARAMETERS,
        handler=handle,
    )


def _run_searches(
    embedder: Embedder,
    store: MemoryStore,
    ctx: ToolContext,
    requests: list[dict],
) -> list[dict]:
    results = []
    all_hit_ids: list = []
    for req in requests:
        query_text = req["query"]
        top_k = int(req.get("topK", settings.top_k))
        include_superseded = bool(req.get("include_superseded", False))
        vec = embedder.embed_query(query_text)
        hits = store.search(
            vec,
            ctx.user_id,
            limit=top_k,
            include_superseded=include_superseded,
        )
        all_hit_ids.extend(h["id"] for h in hits)

        ctx.trace.append({
            "type": "search",
            "user_id": ctx.user_id,
            "query": query_text,
            "top_k": top_k,
            "include_superseded": include_superseded,
            "hits": [_hit_view(h) for h in hits],
        })

        results.append({
            "query": query_text,
            "hits": [_hit_view(h) for h in hits],
        })
    store.touch_recall(list(set(all_hit_ids)))
    return results


def _hit_view(hit: dict) -> dict:
    payload = hit["payload"] or {}
    view = {
        "id": str(hit["id"]),
        "text": payload.get("text"),
        "score": round(hit["score"], 4),
        "created_at": payload.get("created_at"),
        "memory_type": payload.get("memory_type"),
        "status": payload.get("status") or "active",
        "priority": payload.get("priority") or 0,
    }
    if payload.get("supersedes"):
        view["supersedes"] = payload["supersedes"]
    if payload.get("superseded_by"):
        view["superseded_by"] = payload["superseded_by"]
    if payload.get("correction_reason"):
        view["correction_reason"] = payload["correction_reason"]
    return view


def _correct_memory(
    embedder: Embedder,
    store: MemoryStore,
    ctx: ToolContext,
    args: dict,
) -> dict:
    raw_ids = args.get("supersedes") or []
    if isinstance(raw_ids, str):
        raw_ids = [raw_ids]
    ids = list(dict.fromkeys(str(i) for i in raw_ids if str(i).strip()))
    content = str(args.get("content", "")).strip()
    reason = str(args.get("reason", "")).strip()

    if not ids:
        return {
            "ok": False,
            "error": "supersedes 不能为空，请先用 search_memory 找到要更正的记忆 id。",
        }
    if not content:
        return {"ok": False, "error": "content 不能为空。"}

    try:
        records = store.get_points(ids, user_id=ctx.user_id)
    except Exception as exc:  # noqa: BLE001 - 工具层把错误交还给模型
        return {"ok": False, "error": f"读取记忆失败：{exc}"}

    found = {record["id"]: record for record in records}
    missing = [memory_id for memory_id in ids if memory_id not in found]
    if missing:
        return {
            "ok": False,
            "error": f"这些记忆不存在或不属于当前用户：{missing}",
        }

    already_superseded = [
        memory_id
        for memory_id, record in found.items()
        if (record["payload"].get("status") or "active") == "superseded"
    ]
    if already_superseded:
        return {
            "ok": False,
            "error": (
                f"这些记忆已经被更正过，不能再次更正：{already_superseded}。"
                "请先用 search_memory 确认当前有效的记忆。"
            ),
        }

    if len(records) == 1 and records[0]["payload"].get("text") == content:
        return {
            "ok": True,
            "unchanged": True,
            "memory_id": records[0]["id"],
            "content": content,
            "supersedes": [],
            "priority": records[0]["payload"].get("priority") or 0,
        }

    priority = max(int(r["payload"].get("priority") or 0) for r in records) + 1
    vector = embedder.embed_passages([content])[0]
    payload = build_payload(
        ctx.user_id, content, priority=priority, supersedes=ids
    )
    if reason:
        payload["correction_reason"] = reason
    new_id = str(uuid4())

    try:
        store.upsert([PointStruct(id=new_id, vector=vector, payload=payload)])
        store.mark_superseded(ids, new_id, reason or None)
    except Exception as exc:  # noqa: BLE001 - 工具层把错误交还给模型
        return {"ok": False, "error": f"写入更正失败：{exc}"}

    ctx.trace.append({
        "type": "correction",
        "user_id": ctx.user_id,
        "new_id": new_id,
        "supersedes": ids,
        "content": content,
        "priority": priority,
        "reason": reason or None,
        "old": [
            {"id": record["id"], "text": record["payload"].get("text")}
            for record in records
        ],
    })
    return {
        "ok": True,
        "unchanged": False,
        "memory_id": new_id,
        "content": content,
        "supersedes": ids,
        "priority": priority,
    }
