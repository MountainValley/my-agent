import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import psycopg
import pytest

from my_agent.agent import Agent
from my_agent.config import settings
from my_agent.memory.assistant_profile import AssistantProfileStore
from my_agent.memory.short_term import ShortTermMemory
from my_agent.tools import Tool, ToolResult, build_default_registry
from my_agent.tools.memory import EVIDENCE_GUIDE, RECALL_GUIDE


def tool_call(call_id: str, name: str, arguments: dict):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(
            name=name, arguments=json.dumps(arguments, ensure_ascii=False)
        ),
    )


class FakeMessage:
    def __init__(self, *calls):
        self.content = None
        self.tool_calls = list(calls)

    def model_dump(self) -> dict:
        return {
            "role": "assistant",
            "content": self.content,
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.function.name,
                        "arguments": call.function.arguments,
                    },
                }
                for call in self.tool_calls
            ],
        }


class FakeLLM:
    def __init__(self, messages: list[FakeMessage]):
        self._messages = list(messages)
        self.requests: list[dict] = []
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self._create)
        )

    def _create(self, **kwargs):
        # Agent 之后还会继续往 messages 里追加消息，这里按调用时刻快照下来
        self.requests.append({
            **kwargs,
            "messages": [dict(m) for m in kwargs["messages"]],
        })
        message = self._messages.pop(0)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(message=message, finish_reason="tool_calls")
            ],
            usage=None,
        )


class FakeEmbedder:
    def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0]

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0] for _ in texts]


class FakeStore:
    def __init__(self):
        self.points = []
        self.recalled: list = []

    def search(self, vector, user_id, limit=5, include_superseded=False):
        if limit == 1:
            return []  # 去重检查：视为没有重复
        return [{
            "id": "hit-1",
            "score": 0.8,
            "payload": {
                "text": "用户偏好靠窗座位",
                "created_at": "2026-01-01T00:00:00",
                "memory_type": "semantic",
            },
        }]

    def touch_recall(self, point_ids):
        self.recalled.extend(point_ids)

    def upsert(self, points):
        self.points.extend(points)


def make_agent(core_db, messages: list[FakeMessage]) -> Agent:
    agent = Agent.__new__(Agent)
    agent.db = core_db
    agent.llm = FakeLLM(messages)
    agent.short_term = ShortTermMemory(core_db)
    agent.embedder = FakeEmbedder()
    agent.store = FakeStore()
    agent.profile_store = AssistantProfileStore(core_db)
    agent.tools = build_default_registry(
        agent.embedder, agent.store, agent.profile_store
    )
    return agent


def test_search_then_respond(core_db):
    agent = make_agent(core_db, [
        FakeMessage(tool_call("c1", "search_memory", {"queries": [{"query": "座位"}]})),
        FakeMessage(tool_call("c2", "respond_to_user", {
            "answer": "靠窗",
            "memory_save": ["用户偏好靠窗座位。"],
        })),
    ])

    answer, trace = agent.chat_with_trace("u1", "我喜欢什么座位？")

    assert answer == "靠窗"
    assert [t["type"] for t in trace] == ["llm", "search", "llm", "save"]
    assert "当前时间" in agent.llm.requests[0]["messages"][0]["content"]
    assert {t["function"]["name"] for t in agent.llm.requests[0]["tools"]} == {
        "search_memory",
        "correct_memory",
        "respond_to_user",
        "update_assistant_profile",
        "list_assistant_profile_versions",
        "rollback_assistant_profile",
    }

    second_messages = agent.llm.requests[1]["messages"]
    assert EVIDENCE_GUIDE in second_messages[0]["content"] and RECALL_GUIDE not in second_messages[0]["content"]
    assert second_messages[-1]["tool_call_id"] == "c1"
    assert json.loads(second_messages[-1]["content"])[0]["query"] == "座位"

    assert len(agent.store.points) == 1
    payload = agent.store.points[0].payload
    assert payload["text"] == "用户偏好靠窗座位。"
    assert "source_turn_ids" not in payload
    assert agent.store.recalled == ["hit-1"]

    saved = agent.short_term.get_recent_messages("u1")
    receipt = json.loads(saved[-1]["content"])
    assert saved[-1]["role"] == "tool" and saved[-1]["tool_call_id"] == "c2"
    assert receipt["delivery"] == "回答已展示给用户。"
    assert receipt["writes"] == [{"status": "written", "id": str(agent.store.points[0].id),
                                   "created_at": payload["created_at"]}]


def test_search_and_respond_in_same_round_defers_answer(core_db):
    agent = make_agent(core_db, [
        FakeMessage(
            tool_call("c1", "search_memory", {"queries": [{"query": "座位"}]}),
            tool_call("c2", "respond_to_user", {"answer": "过早的回答"}),
        ),
        FakeMessage(tool_call("c3", "respond_to_user", {"answer": "靠窗"})),
    ])

    answer, trace = agent.chat_with_trace("u1", "我喜欢什么座位？")

    assert answer == "靠窗"
    assert [t["type"] for t in trace] == ["llm", "search", "llm", "save"]
    second_messages = agent.llm.requests[1]["messages"]
    assert second_messages[-2]["tool_call_id"] == "c1"
    assert second_messages[-1]["tool_call_id"] == "c2"
    assert "再决定最终回答" in second_messages[-1]["content"]
    saved = agent.short_term.get_recent_messages("u1")
    assert [m["tool_call_id"] for m in saved if m["role"] == "tool"] == ["c1", "c3"]
    assert "过早的回答" not in json.dumps(saved, ensure_ascii=False)
    assert [t["function"]["name"] for t in agent.llm.requests[1]["tools"]] == [
        "respond_to_user"
    ]


def test_repeated_profile_update_is_not_executed_twice(core_db, caplog):
    agent = make_agent(core_db, [
        FakeMessage(tool_call("c1", "update_assistant_profile", {
            "content": "语气轻松", "reason": "用户要求",
        })),
        FakeMessage(tool_call("c2", "update_assistant_profile", {
            "reason": "用户要求", "content": "语气轻松",
        })),
        FakeMessage(tool_call("c3", "respond_to_user", {"answer": "好啊"})),
    ])

    assert agent.chat("a", "放轻松") == "好啊"
    assert len(agent.profile_store.list_versions("a")) == 1
    assert agent.llm.requests[2]["messages"][-1]["tool_call_id"] == "c1"
    assert [t["function"]["name"] for t in agent.llm.requests[2]["tools"]] == [
        "respond_to_user"
    ]
    assert "重复调用" in caplog.text and "update_assistant_profile" in caplog.text
    assert "语气轻松" not in caplog.text


def test_single_iteration_is_reserved_for_final_answer(core_db, monkeypatch):
    monkeypatch.setattr(settings, "agent_max_iterations", 1)
    agent = make_agent(core_db, [
        FakeMessage(tool_call("c1", "respond_to_user", {"answer": "你好"}))
    ])
    assert agent.chat("a", "hi") == "你好"
    assert len(agent.llm.requests) == 1
    assert RECALL_GUIDE not in agent.llm.requests[0]["messages"][0]["content"]
    assert [t["function"]["name"] for t in agent.llm.requests[0]["tools"]] == [
        "respond_to_user"
    ]


def test_multiple_replies_share_one_final_slot(core_db, monkeypatch):
    monkeypatch.setattr(settings, "agent_max_iterations", 1)
    agent = make_agent(core_db, [FakeMessage(
        tool_call("a", "respond_to_user", {"answer": "A", "memory_save": ["discard"]}),
        tool_call("b", "respond_to_user", {"answer": "B", "memory_save": ["keep"]}),
    )])
    run = agent.chat_run("u", "hi")
    assert len(agent.llm.requests) == 1 and run.answer == "B"
    assert [c["id"] for c in run.trace[0]["tool_calls"]] == ["a", "b"]
    _, reply, receipt = agent.short_term.get_recent_messages("u")
    call, = reply["tool_calls"]
    assert call["id"] == receipt["tool_call_id"] == "b"
    assert [p.payload["text"] for p in agent.store.points] == ["keep"]


@pytest.mark.parametrize("stage", ["history", "receipt", "agenda"])
def test_post_delivery_failure_does_not_invalidate_answer(core_db, monkeypatch, stage):
    agent = make_agent(core_db, [FakeMessage(tool_call(
        "a", "respond_to_user", {"answer": "done", "memory_save": ["fact"]}
    ))])
    agent.enable_planning()

    def unavailable(*args, **kwargs):
        raise psycopg.OperationalError("sensitive information")

    target, method = {
        "history": (agent.short_term, "save_turn"),
        "receipt": (agent.short_term, "record_writes"),
        "agenda": (agent.agenda, "end_turn"),
    }[stage]
    monkeypatch.setattr(target, method, unavailable)
    run = agent.chat_run("u", "hi")
    assert run.answer == "done" and run.status == "degraded"
    warnings = [step for step in run.trace if step["type"] == "warning"]
    assert warnings == [{"type": "warning", "stage": stage, "name": "OperationalError"}]
    assert len(agent.llm.requests) == len(agent.store.points) == 1
    history = agent.short_term.get_recent_messages("u")
    assert bool(history) == (stage != "history")
    assert ("memory_save" in json.dumps(history)) == (stage == "agenda")


def test_unknown_tool_raises(core_db):
    agent = make_agent(core_db, [
        FakeMessage(tool_call("c1", "no_such_tool", {})),
    ])

    with pytest.raises(RuntimeError, match="未注册"):
        agent.chat_with_trace("u1", "hi")


def test_profile_update_refreshes_system_prompt_in_same_turn(core_db):
    agent = make_agent(core_db, [
        FakeMessage(tool_call("c1", "update_assistant_profile", {
            "content": "以后说话温柔一点",
            "reason": "用户要求",
        })),
        FakeMessage(tool_call("c2", "respond_to_user", {"answer": "好的"})),
    ])

    answer, _ = agent.chat_with_trace("u1", "以后说话温柔一点")

    assert answer == "好的"
    assert "用户尚未设置" in agent.llm.requests[0]["messages"][0]["content"]
    assert "以后说话温柔一点" in agent.llm.requests[1]["messages"][0]["content"]
    assert "当前版本：v1" in agent.llm.requests[1]["messages"][0]["content"]


def test_custom_tool_can_be_registered(core_db):
    def handler(args, ctx) -> ToolResult:
        ctx.trace.append({"type": "custom", "text": args["text"]})
        return ToolResult(content="echo: " + args["text"])

    agent = make_agent(core_db, [
        FakeMessage(tool_call("c1", "echo", {"text": "hi"})),
        FakeMessage(tool_call("c2", "respond_to_user", {"answer": "ok"})),
    ])
    agent.register_tool(Tool(
        name="echo",
        description="echo text",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        handler=handler,
    ))

    answer, trace = agent.chat_with_trace("u1", "hi")

    assert answer == "ok"
    assert [t["function"]["name"] for t in agent.llm.requests[0]["tools"]] == [
        "search_memory",
        "correct_memory",
        "respond_to_user",
        "update_assistant_profile",
        "list_assistant_profile_versions",
        "rollback_assistant_profile",
        "echo",
    ]
    assert {"type": "custom", "text": "hi"} in trace
    assert agent.llm.requests[1]["messages"][-1]["content"] == "echo: hi"


def test_replay_policy_filters_only_temporary_call_pairs(core_db):
    agent = make_agent(core_db, [
        FakeMessage(
            tool_call("c1", "snapshot", {}),
            tool_call("c2", "search_memory", {"queries": [{"query": "座位"}]}),
        ),
        FakeMessage(tool_call("c3", "snapshot", {"page": 2})),
        FakeMessage(tool_call("c4", "respond_to_user", {"answer": "靠窗"})),
        FakeMessage(tool_call("c5", "respond_to_user", {"answer": "下一轮"})),
    ])
    agent.register_tool(Tool(
        name="snapshot", description="读取当前状态", parameters={"type": "object"},
        handler=lambda args, ctx: ToolResult(content="temporary result"),
        replay_intermediate=False,
    ))
    assert agent.chat("u", "看看") == "靠窗"
    saved = agent.short_term.get_recent_messages("u")
    assert [m["role"] for m in saved] == ["user", "assistant", "tool", "assistant", "tool"]
    assert [c["id"] for m in saved for c in m.get("tool_calls", [])] == ["c2", "c4"]
    assert [m["tool_call_id"] for m in saved if m["role"] == "tool"] == ["c2", "c4"]
    log = agent.short_term.debug
    row = log.page("u")["items"][0]
    assert "temporary result" in json.dumps(log.detail("u", row["id"]))
    agent.chat("u", "再聊聊")
    assert "temporary result" not in json.dumps(agent.llm.requests[-1]["messages"])


def test_short_term_init_leaves_unmanaged_tables_intact(core_db):
    with core_db.transaction() as db:
        db.execute("CREATE TEMP TABLE turn_facts(value TEXT)")
        db.execute("INSERT INTO turn_facts VALUES ('existing')")
    ShortTermMemory(core_db)
    with core_db.transaction() as db:
        assert db.execute("SELECT value FROM turn_facts").fetchall() == [("existing",)]


class FakeShortTerm:
    def __init__(self):
        self.saved: list[tuple[str, list[dict]]] = []
        self._lock = threading.Lock()

    def recent_context(self, user_id: str):
        return [], ()

    def save_turn(self, user_id: str, messages: list[dict], *, prefetch=None) -> None:
        with self._lock:
            self.saved.append((user_id, list(messages)))


class ConcurrentLLM:
    """按当前轮次的 user message 决定工具调用，可被多个线程共享。"""

    def __init__(self):
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self._create)
        )

    def _create(self, **kwargs):
        messages = kwargs["messages"]
        last_user = max(
            i for i, m in enumerate(messages) if m.get("role") == "user"
        )
        user_text = messages[last_user]["content"]
        already_called = any(
            m.get("role") == "tool" for m in messages[last_user:]
        )
        if already_called:
            call = tool_call(
                f"answer-{user_text}",
                "respond_to_user",
                {"answer": f"answer-{user_text}"},
            )
        else:
            call = tool_call(
                f"call-{user_text}", "slow_tool", {"value": user_text}
            )
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=FakeMessage(call), finish_reason="tool_calls"
                )
            ],
            usage=None,
        )


def test_concurrent_chats_do_not_share_trace(core_db):
    agent = make_agent(core_db, [])
    agent.llm = ConcurrentLLM()
    agent.short_term = FakeShortTerm()
    barrier = threading.Barrier(2, timeout=10)

    def handler(args, ctx) -> ToolResult:
        barrier.wait()
        ctx.trace.append({"type": "custom", "value": args["value"]})
        return ToolResult(content="ok")

    agent.register_tool(Tool(
        name="slow_tool",
        description="test",
        parameters={
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
        },
        handler=handler,
    ))

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {
            name: pool.submit(agent.chat_with_trace, name, name)
            for name in ("alice", "bob")
        }
        results = {
            name: future.result(timeout=10)
            for name, future in futures.items()
        }

    for name, (answer, trace) in results.items():
        assert answer == f"answer-{name}"
        assert [t["value"] for t in trace if t["type"] == "custom"] == [name]
        assert sum(1 for t in trace if t["type"] == "llm") == 2
