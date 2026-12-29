from my_agent.agent import Agent

VECTORS = {
    "用户喜欢咖啡": [1.0, 0.0],
    "用户喝咖啡": [0.99, 0.141],
    "用户喜欢喝茶": [0.0, 1.0],
}


class FakeEmbedder:
    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        return [VECTORS[text] for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return VECTORS[text]


class FakeStore:
    def __init__(self, existing: list[dict] | None = None):
        self.existing = existing or []
        self.points = []

    def search(self, vector, user_id, limit=5, include_superseded=False):
        return self.existing[:limit]

    def upsert(self, points):
        self.points.extend(points)


def make_agent(store: FakeStore) -> Agent:
    agent = Agent.__new__(Agent)
    agent.embedder = FakeEmbedder()
    agent.store = store
    return agent


def test_same_batch_exact_duplicate_is_written_once():
    store = FakeStore()
    trace: list[dict] = []

    make_agent(store)._save_facts(
        "u1", ["用户喜欢咖啡", "用户喜欢咖啡"], trace
    )

    assert trace[-1]["written"] == ["用户喜欢咖啡"]
    assert trace[-1]["skipped"] == ["用户喜欢咖啡"]
    assert len(store.points) == 1


def test_same_batch_near_duplicate_uses_dedup_threshold():
    store = FakeStore()
    trace: list[dict] = []

    make_agent(store)._save_facts(
        "u1", ["用户喜欢咖啡", "用户喝咖啡"], trace
    )

    assert trace[-1]["written"] == ["用户喜欢咖啡"]
    assert trace[-1]["skipped"] == ["用户喝咖啡"]
    assert len(store.points) == 1


def test_same_batch_different_facts_are_both_written():
    store = FakeStore()
    trace: list[dict] = []

    make_agent(store)._save_facts(
        "u1", ["用户喜欢咖啡", "用户喜欢喝茶"], trace
    )

    assert trace[-1]["written"] == ["用户喜欢咖啡", "用户喜欢喝茶"]
    assert trace[-1]["skipped"] == []
    assert len(store.points) == 2


def test_existing_store_duplicate_is_still_skipped():
    store = FakeStore(existing=[{"id": "old", "score": 0.95, "payload": {}}])
    trace: list[dict] = []

    make_agent(store)._save_facts("u1", ["用户喜欢咖啡"], trace)

    assert trace[-1]["written"] == []
    assert trace[-1]["skipped"] == ["用户喜欢咖啡"]
    assert trace[-1]["results"] == [
        {"status": "skipped", "id": "old", "reason": "existing", "score": 0.95}
    ]
    assert store.points == []
