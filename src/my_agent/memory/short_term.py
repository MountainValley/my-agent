"""短期记忆：保存最近对话轮次的完整 messages 序列。"""
import json
import sqlite3
from datetime import datetime
from pathlib import Path

from my_agent.config import settings


class ShortTermMemory:
    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or settings.short_term_db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    messages TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_turns_user_id "
                "ON chat_turns (user_id, id DESC)"
            )
            # 旧版本的 turn_facts 没有读取方，事实正文已经存在 Qdrant 里，
            # 这里清理掉遗留表。
            conn.execute("DROP TABLE IF EXISTS turn_facts")

    def save_turn(self, user_id: str, messages: list[dict]) -> int:
        """保存一个完整对话轮次的 messages 序列，返回 turn id。"""
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute(
                "INSERT INTO chat_turns (user_id, messages, created_at) "
                "VALUES (?, ?, ?)",
                (
                    user_id,
                    json.dumps(messages, ensure_ascii=False),
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )
            return cur.lastrowid

    def get_recent_messages(
        self, user_id: str, limit: int | None = None
    ) -> list[dict]:
        """回放最近 N 个对话轮次的全部 messages（按时间顺序拼接）。"""
        n = limit or settings.short_term_limit
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT messages FROM chat_turns "
                "WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (user_id, n),
            ).fetchall()
        out: list[dict] = []
        for (msgs_json,) in reversed(rows):
            out.extend(json.loads(msgs_json))
        return out
