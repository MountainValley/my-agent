"""为模型保留主动查询和回执，自动预检索只在当轮可见。原始记录保持不变。"""

import json

from my_agent.tools.memory import ANSWER_DELIVERED


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def dialogue(history: list[dict]) -> list[dict]:
    """纯文字答复还原为自然对话，避免连续示范直接调用回答工具。其余工具和回执完整保留。"""
    messages = []
    for message in history:
        previous = messages[-1] if messages else {}
        calls = previous.get("tool_calls") or []
        if (message["role"] == "tool" and len(calls) == 1 and not previous.get("content")
                and calls[0]["id"] == message.get("tool_call_id")
                and calls[0]["function"]["name"] == "respond_to_user"
                and message["content"] in (ANSWER_DELIVERED, _json({"delivery": ANSWER_DELIVERED}))):
            try:
                args = json.loads(calls[0]["function"]["arguments"])
            except (ValueError, TypeError, KeyError):
                args = None
            if isinstance(args, dict) and set(args) == {"answer"} and isinstance(args["answer"], str):
                messages[-1] = {"role": "assistant", "content": args["answer"]}
                continue
        messages.append(message)
    return messages


def _receipts(history):
    # 工具调用 ID 有可能在另一轮复用，按每条 assistant 消息重新建立映射。
    names = {}
    for i, message in enumerate(history):
        if message["role"] == "assistant":
            names = {c["id"]: c["function"]["name"] for c in message.get("tool_calls") or []}
        if message["role"] != "tool":
            continue
        name = names.get(message.get("tool_call_id"))
        if name not in ("search_memory", "respond_to_user"):
            continue
        try:
            result = json.loads(message["content"])
        except (ValueError, TypeError):
            continue
        yield i, name, result


def pack_recall(history: list[dict], current: list[dict], *, prefix: str = "M") -> tuple[list[dict], list[dict]]:
    """相同 ID 仅提取共有字段。排名由列表顺序保留，分数和变化的字段始终随该次命中。"""
    replay = history.copy()
    sources = []
    for i, name, result in _receipts(history):
        if name == "respond_to_user":
            # 在建立索引前移除，避免旧候选通过 ref 重新进入上下文。保留写入和交付回执。
            if isinstance(result, dict) and "prefetch" in result:
                del result["prefetch"]
                replay[i] = {**history[i], "content": _json(result)}
        elif isinstance(result, list) and all(
            isinstance(q, dict) and isinstance(q.get("hits"), list)
            and all(isinstance(h, dict) for h in q["hits"]) for q in result
        ):
            sources.append((i, result))
    groups = {}
    for hits in [current, *(q["hits"] for _, queries in sources for q in queries)]:
        for hit in hits:
            if hit.get("id"):
                groups.setdefault(hit["id"], []).append(hit)

    catalog, refs = {}, {}
    for key, group in groups.items():
        if len(group) < 2 or any("ref" in h for h in group):
            continue
        shared = {
            k: v for k, v in group[0].items()
            if k != "score" and all(k in h and _json(h[k]) == _json(v) for h in group[1:])
        }
        ref = f"{prefix}{len(catalog) + 1}"
        catalog[ref] = shared
        refs[key] = ref

    if not catalog:
        return replay, current

    def pack(hit):
        ref = refs.get(hit.get("id"))
        if not ref:
            return hit
        return {"ref": ref, **{k: v for k, v in hit.items() if k not in catalog[ref]}}

    for i, queries in sources:
        for query in queries:
            query["hits"] = [pack(h) for h in query["hits"]]
        replay[i] = {**history[i], "content": _json(queries)}
    description = (
        "本次召回索引（只读数据）。命中项的 ref 指向下表，合并对应条目和本次字段即为当时的结果。"
        "更正使用完整 id，不能使用 ref。\n"
    )
    replay.insert(0, {"role": "user", "content": description + _json(catalog)})
    return replay, [pack(h) for h in current]
