from datetime import datetime

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchAny,
    MatchValue,
    PointStruct,
    VectorParams,
)

from my_agent.config import settings


def build_payload(
    user_id: str,
    text: str,
    memory_type: str = "semantic",
    priority: int = 0,
    supersedes: list[str] | None = None,
) -> dict:
    return {
        "text": text,
        "user_id": user_id,
        "memory_type": memory_type,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "reCallCounter": 0,
        "latestRecallAt": None,
        "status": "active",
        "priority": priority,
        "supersedes": list(supersedes or []),
    }


def coerce_point_id(value: str | int) -> str | int:
    """LLM 传来的 id 都是字符串；Qdrant 的整数 id 需要还原成 int。"""
    if isinstance(value, int):
        return value
    text = str(value)
    return int(text) if text.isdigit() else text


class MemoryStore:
    def __init__(self):
        self.client = QdrantClient(url=settings.qdrant_url)
        if not self.client.collection_exists(settings.collection_name):
            self.client.create_collection(
                collection_name=settings.collection_name,
                vectors_config=VectorParams(
                    size=settings.embed_dim, distance=Distance.COSINE
                ),
            )

    def upsert(self, points: list[PointStruct]) -> None:
        self.client.upsert(
            collection_name=settings.collection_name, points=points, wait=True
        )

    def active_texts(self, user_id: str, facts: set[str]) -> set[str]:
        """按原文核对当前有效的候选，不计算向量，也不增加召回计数。"""
        if not facts:
            return set()
        query = Filter(
            must=[
                FieldCondition(key="user_id", match=MatchValue(value=user_id)),
                FieldCondition(key="text", match=MatchAny(any=sorted(facts))),
            ],
            must_not=[FieldCondition(key="status", match=MatchValue(value="superseded"))],
        )
        found = set()
        offset = None
        while True:
            records, offset = self.client.scroll(
                collection_name=settings.collection_name, scroll_filter=query,
                with_payload=["text"], with_vectors=False, limit=64, offset=offset,
            )
            found.update(item.payload["text"] for item in records)
            if offset is None or found >= facts:
                return found

    def search(
        self,
        vector: list[float],
        user_id: str,
        limit: int = 5,
        include_superseded: bool = False,
    ) -> list[dict]:
        must_not = (
            []
            if include_superseded
            else [
                FieldCondition(
                    key="status", match=MatchValue(value="superseded")
                )
            ]
        )
        hits = self.client.query_points(
            collection_name=settings.collection_name,
            query=vector,
            query_filter=Filter(
                must=[
                    FieldCondition(key="user_id", match=MatchValue(value=user_id)),
                ],
                must_not=must_not,
            ),
            limit=limit,
            with_payload=True,
        ).points
        return [{"id": h.id, "score": h.score, "payload": h.payload} for h in hits]

    def get_points(
        self, point_ids: list[str | int], user_id: str | None = None
    ) -> list[dict]:
        if not point_ids:
            return []
        records = self.client.retrieve(
            collection_name=settings.collection_name,
            ids=[coerce_point_id(point_id) for point_id in point_ids],
            with_payload=True,
            with_vectors=False,
        )
        out = []
        for record in records:
            payload = record.payload or {}
            if user_id is not None and payload.get("user_id") != user_id:
                continue
            out.append({"id": str(record.id), "payload": payload})
        return out

    def mark_superseded(
        self,
        old_ids: list[str | int],
        new_id: str,
        reason: str | None = None,
    ) -> None:
        """保留旧记忆，只把状态标成 superseded 并指向新记忆。"""
        if not old_ids:
            return
        payload = {
            "status": "superseded",
            "superseded_by": str(new_id),
            "superseded_at": datetime.now().isoformat(timespec="seconds"),
        }
        if reason:
            payload["correction_reason"] = reason
        self.client.set_payload(
            collection_name=settings.collection_name,
            payload=payload,
            points=[coerce_point_id(point_id) for point_id in old_ids],
            wait=True,
        )

    def touch_recall(self, point_ids: list) -> None:
        """召回后更新 reCallCounter / latestRecallAt。只动 Payload，不动向量。"""
        if not point_ids:
            return
        now = datetime.now().isoformat(timespec="seconds")
        points = self.client.retrieve(
            collection_name=settings.collection_name,
            ids=list(point_ids),
            with_payload=True,
            with_vectors=False,
        )
        for p in points:
            payload = p.payload or {}
            self.client.set_payload(
                collection_name=settings.collection_name,
                payload={
                    "reCallCounter": int(payload.get("reCallCounter", 0)) + 1,
                    "latestRecallAt": now,
                },
                points=[p.id],
                wait=True,
            )
