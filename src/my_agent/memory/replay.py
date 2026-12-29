"""只为当前模型请求合并重复的召回字段，原查询、调用配对和数据库记录保持不变。"""

import json


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _search_results(history):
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
        if name == "search_memory" and isinstance(result, list):
            queries = result
        elif name == "respond_to_user" and isinstance(result, dict) and result.get("prefetch"):
            queries = [result["prefetch"]]
        else:
            continue
        if all(isinstance(q, dict) and isinstance(q.get("hits"), list)
               and all(isinstance(h, dict) for h in q["hits"]) for q in queries):
            yield i, result, queries


def pack_recall(history: list[dict], current: list[dict]) -> tuple[list[dict], list[dict]]:
    """相同 ID 仅提取共有字段。排名由列表顺序保留，分数和变化的字段始终随该次命中。"""
    sources = list(_search_results(history))
    groups = {}
    for hits in [current, *(q["hits"] for _, _, queries in sources for q in queries)]:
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
        ref = f"M{len(catalog) + 1}"
        catalog[ref] = shared
        refs[key] = ref

    if not catalog:
        return history, current

    def pack(hit):
        ref = refs.get(hit.get("id"))
        if not ref:
            return hit
        return {"ref": ref, **{k: v for k, v in hit.items() if k not in catalog[ref]}}

    replay = history.copy()
    for i, result, queries in sources:
        for query in queries:
            query["hits"] = [pack(h) for h in query["hits"]]
        replay[i] = {**history[i], "content": _json(result)}
    description = (
        "本次召回索引（只读数据）。命中项的 ref 指向下表，合并对应条目和本次字段即为当时的结果。"
        "更正使用完整 id，不能使用 ref。\n"
    )
    replay.insert(0, {"role": "user", "content": description + _json(catalog)})
    return replay, [pack(h) for h in current]
