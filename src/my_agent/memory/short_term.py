"""短期记忆：保存最近对话轮次的完整 messages 序列。"""

import json

from psycopg.types.json import Jsonb

from my_agent.config import settings
from my_agent.database import Database, local_time
from my_agent.debug_log import DebugLog


def _replies(messages: list[dict]):
    for message in messages:
        for call in message.get("tool_calls") or []:
            fn = call["function"]
            if fn["name"] == "respond_to_user":
                yield fn


class ShortTermMemory:
    def __init__(self, database: Database):
        self.db = database
        self.debug = DebugLog(database)

    def save_turn(self, user_id: str, messages: list[dict]) -> int:
        """保存一个完整对话轮次的 messages 序列，返回 turn id。"""
        with self.db.transaction() as conn:
            return conn.execute(
                "INSERT INTO chat_turns (user_id, messages) VALUES (%s, %s) RETURNING id",
                (user_id, Jsonb(messages)),
            ).fetchone()[0]

    def record_writes(self, turn_id: int, written: int, skipped: int) -> None:
        """仅在长期记忆存储确认后记录数量，不再保存第二份原文。"""
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO turn_memory_stats VALUES (%s,%s,%s)",
                (turn_id, written, skipped),
            )

    def _recent_turns(self, user_id: str, limit: int):
        with self.db.transaction() as conn:
            return conn.execute(
                """SELECT t.created_at,t.messages,s.written,s.skipped
                   FROM chat_turns t LEFT JOIN turn_memory_stats s ON s.turn_id=t.id
                   WHERE t.user_id=%s ORDER BY t.id DESC LIMIT %s""",
                (user_id, limit),
            ).fetchall()

    def has_recent_answer(self, user_id: str, answer: str) -> bool:
        """恢复场景时核对台词是否仍在模型能看到的历史范围内。"""
        return any(
            json.loads(fn["arguments"]).get("answer") == answer
            for _, messages, _, _ in self._recent_turns(user_id, settings.short_term_limit)
            for fn in _replies(messages)
        )

    def recent_writes(self, user_id: str):
        for at, messages, written, skipped in self._recent_turns(user_id, 6):
            calls = list(_replies(messages))
            args = json.loads(calls[-1]["arguments"]) if calls else {}
            yield local_time(at), args.get("memory_save", []), written, skipped

    def get_recent_messages(
        self, user_id: str, limit: int | None = None, *, dated: bool = False
    ) -> list[dict]:
        """回放最近 N 个对话轮次的全部 messages（按时间顺序拼接）。"""
        rows = self._recent_turns(user_id, limit or settings.short_term_limit)
        out: list[dict] = []
        for at, messages, written, _ in reversed(rows):
            if dated:
                for message in messages:
                    if message.get("role") == "user" and isinstance(
                        message.get("content"), str
                    ):
                        message["content"] = f"[{local_time(at)}] {message['content']}"
            # 不改原始历史。失败、写入中和旧版无回执的候选仅供调试台核对。
            if written is None:
                for fn in _replies(messages):
                    args = json.loads(fn["arguments"])
                    args.pop("memory_save", None)
                    fn["arguments"] = json.dumps(args, ensure_ascii=False)
            out.extend(messages)
        return out
