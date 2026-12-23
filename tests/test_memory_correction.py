import json

from my_agent.memory.store import build_payload, coerce_point_id
from my_agent.tools import ToolContext
from my_agent.tools.memory import (
    build_correct_memory_tool,
    build_search_memory_tool,
)


class FakeEmbedder:
    def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0]

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0] for _ in texts]


class FakeStore:
    def __init__(self, records: dict):
        self.records = records
        self.recalled: list = []

    def get_points(self, ids, user_id=None):
        return [
            {"id": memory_id, "payload": dict(self.records[memory_id]["payload"])}
            for memory_id in ids
            if memory_id in self.records
            and (
                user_id is None
                or self.records[memory_id]["payload"]["user_id"] == user_id
            )
        ]

    def upsert(self, points):
        for point in points:
            self.records[str(point.id)] = {
                "id": str(point.id),
                "payload": dict(point.payload),
            }

    def mark_superseded(self, ids, new_id, reason=None):
        for memory_id in ids:
            payload = self.records[memory_id]["payload"]
            payload["status"] = "superseded"
            payload["superseded_by"] = new_id

    def search(self, vector, user_id, limit=5, include_superseded=False):
        out = []
        for record in self.records.values():
            payload = record["payload"]
            if payload["user_id"] != user_id:
                continue
            if not include_superseded and payload.get("status") == "superseded":
                continue
            out.append({
                "id": record["id"],
                "score": 0.9,
                "payload": payload,
            })
        return out[:limit]

    def touch_recall(self, point_ids):
        self.recalled.extend(point_ids)


def seed() -> dict:
    return {
        "m1": {
            "id": "m1",
            "payload": {
                "text": "用户住在北京",
                "user_id": "u1",
                "memory_type": "semantic",
                "created_at": "2026-01-01T00:00:00",
                "status": "active",
                "priority": 0,
                "supersedes": [],
            },
        }
    }


def test_correct_memory_supersedes_without_deleting():
    store = FakeStore(seed())
    trace: list[dict] = []
    ctx = ToolContext(user_id="u1", trace=trace)
    tool = build_correct_memory_tool(FakeEmbedder(), store)

    data = json.loads(tool.handler({
        "supersedes": ["m1"],
        "content": "用户现在住在上海",
        "reason": "用户更正",
    }, ctx).content)

    assert data["ok"] is True
    new_id = data["memory_id"]
    assert data["priority"] == 1

    old_payload = store.records["m1"]["payload"]
    assert old_payload["text"] == "用户住在北京"
    assert old_payload["status"] == "superseded"
    assert old_payload["superseded_by"] == new_id

    new_payload = store.records[new_id]["payload"]
    assert new_payload["text"] == "用户现在住在上海"
    assert new_payload["status"] == "active"
    assert new_payload["priority"] == 1
    assert new_payload["supersedes"] == ["m1"]
    assert trace[-1]["type"] == "correction"
    assert trace[-1]["old"] == [{"id": "m1", "text": "用户住在北京"}]

    active = store.search([1.0, 0.0], "u1")
    assert [hit["id"] for hit in active] == [new_id]

    both = store.search([1.0, 0.0], "u1", include_superseded=True)
    assert {hit["id"] for hit in both} == {"m1", new_id}

    second = json.loads(tool.handler({
        "supersedes": [new_id],
        "content": "用户现在住在杭州",
    }, ctx).content)
    assert second["ok"] is True
    assert second["priority"] == 2
    assert store.records[new_id]["payload"]["status"] == "superseded"

    stale = json.loads(tool.handler({
        "supersedes": ["m1"],
        "content": "不该成功",
    }, ctx).content)
    assert stale["ok"] is False


def test_correct_memory_rejects_foreign_or_unknown_ids():
    store = FakeStore(seed())
    ctx = ToolContext(user_id="u2", trace=[])
    tool = build_correct_memory_tool(FakeEmbedder(), store)

    data = json.loads(tool.handler({
        "supersedes": ["m1"],
        "content": "用户现在住在上海",
    }, ctx).content)
    assert data["ok"] is False
    assert store.records["m1"]["payload"]["status"] == "active"

    missing = json.loads(tool.handler({
        "supersedes": ["nope"],
        "content": "x",
    }, ctx).content)
    assert missing["ok"] is False


def test_search_memory_returns_ids_and_history_flag():
    records = seed()
    records["m2"] = {
        "id": "m2",
        "payload": {
            "text": "用户以前住在北京",
            "user_id": "u1",
            "memory_type": "semantic",
            "created_at": "2025-01-01T00:00:00",
            "status": "superseded",
            "priority": 0,
            "superseded_by": "m1",
            "supersedes": [],
        },
    }
    store = FakeStore(records)
    tool = build_search_memory_tool(FakeEmbedder(), store)

    ctx = ToolContext(user_id="u1", trace=[])
    data = json.loads(tool.handler({
        "queries": [{"query": "住哪"}],
    }, ctx).content)
    assert [hit["id"] for hit in data[0]["hits"]] == ["m1"]
    assert data[0]["hits"][0]["status"] == "active"
    assert ctx.trace[-1]["include_superseded"] is False

    ctx = ToolContext(user_id="u1", trace=[])
    data = json.loads(tool.handler({
        "queries": [{"query": "住哪", "include_superseded": True}],
    }, ctx).content)
    assert {hit["id"] for hit in data[0]["hits"]} == {"m1", "m2"}
    statuses = {hit["id"]: hit["status"] for hit in data[0]["hits"]}
    assert statuses == {"m1": "active", "m2": "superseded"}
    assert ctx.trace[-1]["include_superseded"] is True


def test_build_payload_marks_active_and_priority():
    payload = build_payload("u1", "事实", priority=2, supersedes=["old"])

    assert payload["status"] == "active"
    assert payload["priority"] == 2
    assert payload["supersedes"] == ["old"]
    assert "source_turn_ids" not in payload
    assert coerce_point_id("12") == 12
    assert coerce_point_id("abc") == "abc"
