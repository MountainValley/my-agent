import json
from copy import deepcopy
from unittest.mock import Mock

from test_agent_loop import FakeMessage, make_agent, tool_call

from my_agent.memory.replay import pack_recall
from my_agent.memory.short_term import ShortTermMemory
from my_agent.scene import SceneRequest


def pair(name, result):
    return [
        FakeMessage(tool_call("reused", name, {})).model_dump(),
        {"role": "tool", "tool_call_id": "reused", "content": json.dumps(result, ensure_ascii=False)},
    ]


def test_recall_catalog_is_lossless_across_queries_prefetch_and_corrections():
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
            "prefetch": {"query": "D", "hits": [{**hit, "status": "superseded", "score": 0.74}]},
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
    for old, new in zip(history, packed[1:], strict=True):
        if old["role"] == "tool":
            assert new["tool_call_id"] == old["tool_call_id"]
            assert restore(json.loads(new["content"])) == json.loads(old["content"])
        else:
            assert new == old


def test_new_turn_replays_prefetch_search_and_exact_write_receipts(core_db):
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
    assert json.dumps(prompt, ensure_ascii=False).count("用户偏好靠窗座位") == 1
    assert json.loads(prompt[-2]["content"])["writes"] == receipt["writes"]
    assert memory.get_recent_messages("a")[:len(original)] == original
    with core_db.transaction() as db:
        stored = db.execute(
            """SELECT messages, prefetch, results FROM chat_turns t
               JOIN turn_memory_stats s ON s.turn_id=t.id WHERE user_id='a' ORDER BY id"""
        ).fetchone()
    assert json.loads(stored[0][2]["content"])[0] == search
    assert stored[1] == receipt["prefetch"] and stored[2] == receipt["writes"]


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
