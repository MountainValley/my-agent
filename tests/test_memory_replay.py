import json
from copy import deepcopy
from unittest.mock import Mock

from test_agent_loop import FakeMessage, make_agent, tool_call

from my_agent.memory.replay import dialogue, pack_recall
from my_agent.memory.short_term import ShortTermMemory
from my_agent.scene import SceneRequest
from my_agent.tools.memory import ANSWER_DELIVERED, EVIDENCE_GUIDE, RECALL_GUIDE


def pair(name, result):
    return [
        FakeMessage(tool_call("reused", name, {})).model_dump(),
        {"role": "tool", "tool_call_id": "reused", "content": json.dumps(result, ensure_ascii=False)},
    ]


def test_replay_preserves_explicit_queries_and_corrections_but_drops_past_prefetch():
    hit = {"id": "id-1", "score": 0.85, "text": "原始事实" * 90, "created_at": "2026-01-01",
           "reCallCounter": 2, "metadata": {"labels": [1, True]}}
    other = {**hit, "id": "other"}
    history = [
        *pair("search_memory", [
            {"query": "A", "hits": [hit, other]},
            {"query": "B", "hits": [{**hit, "score": 0.83, "reCallCounter": 3}]},
            {"query": "C", "hits": []},
        ]),
        *pair("correct_memory", {"ok": True, "supersedes": ["id-1"], "memory_id": "id-2"}),
        *pair("respond_to_user", {
            "prefetch": {"query": "D", "hits": [{**hit, "status": "superseded", "score": 0.74},
                                                   {"id": "unused", "text": "旧的无关候选"}]},
            "writes": [{"status": "written", "id": "id-3"}],
        }),
    ]
    current = [{**hit, "score": 0.6, "latestRecallAt": "2026-01-08"}]
    original = deepcopy((history, current))
    packed, now = pack_recall(history, current)
    assert (history, current) == original
    assert len(json.dumps((packed, now))) < len(json.dumps(original))
    catalog = json.loads(packed[0]["content"].split("\n", 1)[1])
    shared, = catalog.values()
    assert "score" not in shared and "reCallCounter" not in shared and shared["id"] == "id-1"

    def restore(value):
        if isinstance(value, list):
            return [restore(v) for v in value]
        if isinstance(value, dict):
            return {**catalog.get(value.get("ref"), {}),
                    **{k: restore(v) for k, v in value.items() if k != "ref"}}
        return value

    assert restore(now) == current
    assert "旧的无关候选" not in json.dumps(packed, ensure_ascii=False)
    for old, new in zip(history, packed[1:], strict=True):
        if old["role"] == "tool":
            assert new["tool_call_id"] == old["tool_call_id"]
            expected = json.loads(old["content"])
            if isinstance(expected, dict):
                expected.pop("prefetch", None)
            assert restore(json.loads(new["content"])) == expected
        else:
            assert new == old


def test_new_turn_preserves_raw_prefetch_and_replays_only_search_and_write_receipts(core_db):
    facts = ["用户偏好手写", "用户偏好手写"]
    messages = [
        FakeMessage(tool_call("read", "search_memory", {"queries": [{"query": "输入方式"}]})),
        FakeMessage(tool_call("save", "respond_to_user", {"answer": "好", "memory_save": facts})),
        FakeMessage(tool_call("next", "respond_to_user", {"answer": "继续"})),
    ]
    agent = make_agent(core_db, messages)
    req = SceneRequest(user_id="a", message="我习惯手写", world={"version": "v1", "revision": 0, "summary": "桌面"})
    browser = Mock(return_value={"ok": True, "active": "room", "completed": 0})
    agent.render_scene(req, browser=browser)
    with core_db.transaction() as db:
        db.execute("UPDATE debug_runs SET trace=NULL WHERE user_id='a'")
    memory = ShortTermMemory(core_db)
    summary, = memory.debug.page("a")["items"]
    expired = memory.debug.detail("a", summary["id"])
    assert expired["trace_expired"] and expired["prefetches"] == expired["active_searches"] == 1
    original = memory.get_recent_messages("a")
    assert not memory.get_recent_messages("b")
    search = json.loads(original[2]["content"])[0]
    assert search["query"] == "输入方式" and not search["include_superseded"]
    assert search["top_k"] > 0
    receipt = json.loads(original[-1]["content"])
    assert receipt["prefetch"]["query"] == req.message
    assert receipt["prefetch"]["hits"] == search["hits"]
    point, = agent.store.points
    assert receipt["writes"] == [
        {"status": "written", "id": str(point.id), "created_at": point.payload["created_at"]},
        {"status": "skipped", "id": str(point.id), "reason": "batch"},
    ]
    agent.short_term = memory
    assert agent.chat("a", "继续") == "继续"
    assert len(agent.llm.requests) == 3
    prompt = agent.llm.requests[-1]["messages"]
    assert RECALL_GUIDE in prompt[0]["content"]
    assert json.dumps(prompt, ensure_ascii=False).count("用户偏好靠窗座位") == 1
    assert "prefetch" not in json.loads(prompt[-2]["content"])
    assert json.loads(prompt[-2]["content"])["writes"] == receipt["writes"]
    assert memory.get_recent_messages("a")[:len(original)] == original
    with core_db.transaction() as db:
        stored = db.execute(
            """SELECT messages, prefetch, results FROM chat_turns t
               JOIN turn_memory_stats s ON s.turn_id=t.id WHERE user_id='a' ORDER BY id"""
        ).fetchone()
    assert json.loads(stored[0][2]["content"])[0] == search
    assert stored[1] == receipt["prefetch"] and stored[2] == receipt["writes"]


def test_model_sees_only_current_automatic_candidates_even_without_catalog():
    hit = {"id": "repeat", "score": 0.8, "text": "旧候选"}
    history = pair("respond_to_user", {
        "prefetch": {"query": "早前话题", "hits": [hit]}, "delivery": "已展示",
    })
    current = [{**hit, "text": "新候选"}]
    packed, now = pack_recall(history, current)
    assert now == current and len(packed) == 2
    assert json.loads(packed[-1]["content"]) == {"delivery": "已展示"}
    assert "prefetch" in json.loads(history[-1]["content"])


def test_dialogue_keeps_text_and_only_folds_plain_delivered_answers():
    answer = "第一行\n第二行"
    reply = FakeMessage(tool_call("r", "respond_to_user", {"answer": answer})).model_dump()
    receipt = {"role": "tool", "tool_call_id": "r", "content": ANSWER_DELIVERED}
    prefetch = {"prefetch": {"hits": []}, "delivery": ANSWER_DELIVERED}
    original = [reply, receipt, reply, {**receipt, "content": json.dumps(prefetch)}]
    packed, _ = pack_recall(original, [])
    assert dialogue(packed) == [{"role": "assistant", "content": answer}] * 2
    assert original[1] == receipt and "prefetch" in original[-1]["content"]
    for other in [
        {**receipt, "tool_call_id": "other"},
        {**receipt, "content": "操作未确认。"},
        {**receipt, "content": ANSWER_DELIVERED + " 已确认的操作：应用已发布"},
        {**receipt, "content": json.dumps({"delivery": ANSWER_DELIVERED, "writes": []})},
    ]:
        assert dialogue([reply, other]) == [reply, other]
    multi = FakeMessage(tool_call("s", "search_memory", {}), tool_call("r", "respond_to_user", {}))
    mixed = [multi.model_dump(), receipt, {**receipt, "tool_call_id": "s", "content": "[]"}]
    assert dialogue(mixed) == mixed


def test_scene_searches_after_prefetch_and_debug_counts_queries(core_db):
    queries = [{"query": "过去提到的运动习惯"}, {"query": "最近的训练计划"}]
    agent = make_agent(core_db, [
        FakeMessage(tool_call("read", "search_memory", {"queries": queries})),
        FakeMessage(tool_call("reply", "respond_to_user", {"answer": "我想起来了"})),
    ])
    request = SceneRequest(user_id="a", message="还有呢", world={"version": "v", "revision": 1, "summary": "桌面"})
    browser = Mock(return_value={"ok": True, "active": "room", "completed": 0})
    agent.render_scene(request, browser=browser)
    assert len(agent.llm.requests) == 2
    assert agent.store.recalled == ["hit-1"]
    first = agent.llm.requests[0]
    assert first["messages"][-3] == {"role": "system", "content": RECALL_GUIDE}
    second = agent.llm.requests[1]["messages"]
    assert {"role": "system", "content": EVIDENCE_GUIDE} in second
    assert {"role": "system", "content": RECALL_GUIDE} not in second
    assert second[-1]["tool_call_id"] == "read"
    assert "本轮预检索候选" in first["messages"][-2]["content"]
    assert any(s["function"]["name"] == "search_memory" for s in first["tools"])
    page, = agent.short_term.debug.page("a")["items"]
    detail = agent.short_term.debug.detail("a", page["id"])
    for record in (page, detail):
        assert record["prefetches"] == 1 and record["active_searches"] == 2
        assert record["searches"] == 3
    assert [t["query"] for t in detail["trace"] if t["type"] == "search"] == [
        request.message, *(q["query"] for q in queries)
    ]
    # 没有预检索回执的旧场景，只有展开真实轨迹才能区分自动和主动查询。
    with core_db.transaction() as db:
        db.execute("UPDATE chat_turns SET prefetch=NULL WHERE user_id='a'")
    legacy, = agent.short_term.debug.page("a")["items"]
    assert legacy["searches"] == 3 and "active_searches" not in legacy
    assert agent.short_term.debug.detail("a", page["id"])["active_searches"] == 2


def test_active_hit_index_precedes_user_and_keeps_original_tool_receipts(core_db):
    queries = [{"query": "计划"}, {"query": "进度"}]
    agent = make_agent(core_db, [
        FakeMessage(tool_call("read", "search_memory", {"queries": queries})),
        FakeMessage(tool_call("reply", "respond_to_user", {"answer": "找到了"})),
    ])
    hit = {"id": "hit-1", "payload": {"text": "记录" * 300}, "score": 0.9}
    agent.store.search = Mock(return_value=[hit])
    request = SceneRequest(user_id="a", message="最近呢", world={"version": "v", "revision": 1, "summary": ""})
    agent.render_scene(request, browser=Mock(return_value={"ok": True, "active": "room", "completed": 0}))
    messages = agent.llm.requests[-1]["messages"]
    assert '"Q1"' in messages[-4]["content"]
    assert messages[-3] == {"role": "user", "content": request.message}
    assert all(q["hits"][0] == {"ref": "Q1", "score": 0.9} for q in json.loads(messages[-1]["content"]))
    raw = next(m for m in agent.short_term.get_recent_messages("a") if m.get("tool_call_id") == "read")
    assert all(q["hits"][0]["text"] == hit["payload"]["text"] for q in json.loads(raw["content"]))


def test_historical_counts_are_not_assigned_to_individual_facts(core_db):
    memory = ShortTermMemory(core_db)
    facts = ["A", "B"]
    reply = FakeMessage(tool_call("r", "respond_to_user", {"answer": "好", "memory_save": facts}))
    messages = [{"role": "user", "content": "AB"}, reply.model_dump()]
    memory.save_turn("a", messages)
    saved = memory.save_turn("a", messages)
    memory.record_writes(saved, 1, 1)
    earlier, later = [m for m in memory.get_recent_messages("a") if m["role"] == "tool"]
    assert json.loads(earlier["content"]) == {"unconfirmed": facts}
    assert json.loads(later["content"]) == {"writes": {"written": 1, "skipped": 1}}
