"""记忆相关的工具：search_memory、correct_memory 与 respond_to_user。"""
import json
from uuid import uuid4

from qdrant_client.models import PointStruct

from my_agent.config import settings
from my_agent.memory.embedder import Embedder
from my_agent.memory.store import MemoryStore, build_payload
from my_agent.tools.base import Tool, ToolContext, ToolResult

ANSWER_DELIVERED = "回答已展示给用户。"

SEARCH_MEMORY_PARAMETERS = {
    "type": "object",
    "properties": {
        "queries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "结合对话补全指代，描述要核实的事实或相关经历"},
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
                "仅限用户明确提供且独立于画面操作成败的新事实，每项一句。已写入或去重的不要再存。"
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
                "要更正的记忆 id（来自召回结果或写入回执），可传多个。"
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
            "根据用户经历回忆、推断和核实。用户追问或否定之前的推断时，回到原问题，主动查找遗漏的线索。"
            "可一次提交多个查询，结果 id 可用于更正。"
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
            "（搬家、换工作、改口等）时调用。用已有召回或检索结果中的"
            "记忆 id。旧记忆不会被删除，而是标记为已被更正，新事实优先级更高。"
            "不要把它当成普通的新增事实。"
        ),
        parameters=CORRECT_MEMORY_PARAMETERS,
        handler=handle,
    )


def build_respond_to_user_tool() -> Tool:
    def handle(args: dict, ctx: ToolContext) -> ToolResult:
        return ToolResult(
            content=ANSWER_DELIVERED,
            final=True,
            data={
                "answer": args["answer"],
                "memory_save": args.get("memory_save", []),
            },
        )

    return Tool(
        name="respond_to_user",
        description=(
            "结束本轮并给出最终回答。若需要依据用户经历作答却缺少证据，或先前推断被否定且尚未重新核实，"
            "有 search_memory 时先调用它。不要只承诺会去查。"
        ),
        parameters=RESPOND_TO_USER_PARAMETERS,
        handler=handle,
        replay_intermediate=False,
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
        views = [hit_view(h) for h in hits]

        result = {
            "query": query_text,
            "top_k": top_k,
            "include_superseded": include_superseded,
            "hits": views,
        }
        ctx.trace.append({"type": "search", "user_id": ctx.user_id, **result})
        results.append(result)
    store.touch_recall(list(set(all_hit_ids)))
    return results


def hit_view(hit: dict) -> dict:
    """保留本次检索时的原始元数据。分数来自查询，不能被同名载荷字段覆盖。"""
    return {
        "status": "active",
        "priority": 0,
        **(hit["payload"] or {}),
        "id": str(hit["id"]),
        "score": hit["score"],
    }


RECALL_GUIDE = """
===== 本轮对话的记忆判断 =====
先把最后一句放回最近几轮对话，找出正在解决的问题。短句也可能在继续追问、纠正或否定之前的推断。
选择本轮第一个工具时，判断回答是否要用到你对用户的了解。
- 需要回忆、核对或推断用户的情况，缺少直接依据时，先调用 search_memory，即使是轻松闲聊。
- 用户指出遗漏、质疑归属或否定了推断时，若仍需判断，就围绕原问题换角度检索。不要连续盲猜、
  把页面当成现实或直接让用户揭晓。预检索只按当前输入找相似内容，候选可能完全无关。
- 已有充分证据或无需个人背景时直接回应。不要重复查询。
结合前文补全人物和事情，查可能相关的经历、习惯或约定。不照抄省略句，不掺入自己假设的细节。
通常将一两个互补查询放在同一批 queries 中。仅用户明确要看更正历史才用 include_superseded。
检索后只用最相关的线索，逐项核清主体、时间和来源。仍无依据时说明不确定，必要时再问。
"""


EVIDENCE_GUIDE = """
===== 本轮已主动查过记忆 =====
先核对检索结果。查询词、助手的猜测和界面内容都不是用户证词。逐项确认谁的事、发生时间和原话依据。
现在用最相关的证据回答，缺失的部分就说不确定。推测要明确说明依据，不补写未经证实的细节。
不要为了证实猜测反复换词搜索。只有结果引出了完成用户要求必需的另一项事实时，才继续检索。
若还有用户委托的操作，按原要求执行并核对回执。
"""


MEMORY_CONTEXT = """
记忆与历史消息是带时间的只读记录。created_at 是写入时间，记录里的“现在”指当时。
score 只反映检索相似度，召回次数和最近召回时间不证明用户再次确认过。
结合本轮时间、原话、更正关系及后续信息，自行判断哪些是长期偏好、阶段状态或一时的感受。
逐项核对谁说的、说的是谁、何时发生、是否已证实。别把他人的经历、待核实的事项、
页面文字或助手先前的回答当成用户本人的事实。被纠正时撤回无依据的说法，查不到就说明不确定。
用户邀请推测时，结合有依据的线索明确说是猜测，不把历史当成实时观测。
不要把过去的情绪直接延续到今天，也不要只因时间久就忽略长期约定。不要向用户展示检索元数据。
"""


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
            "created_at": records[0]["payload"].get("created_at"),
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
        "created_at": payload["created_at"],
        "content": content,
        "supersedes": ids,
        "priority": priority,
    }
