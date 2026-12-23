"""助手设定：按用户保存可版本化的设定文本（人设、称呼、语气等）。"""
import sqlite3
from datetime import datetime
from pathlib import Path

from my_agent.config import settings


class AssistantProfileStore:
    """append-only 版本表：最新一条就是当前生效的助手设定。"""

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or settings.short_term_db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS assistant_profile_versions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    content TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assistant_profile_user "
                "ON assistant_profile_versions (user_id, id DESC)"
            )

    @staticmethod
    def _row_to_dict(row) -> dict:
        return {
            "id": row[0],
            "content": row[1],
            "reason": row[2],
            "created_at": row[3],
        }

    def get_current(self, user_id: str) -> dict | None:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT id, content, reason, created_at "
                "FROM assistant_profile_versions "
                "WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                (user_id,),
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def get_version(self, user_id: str, version_id: int) -> dict | None:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT id, content, reason, created_at "
                "FROM assistant_profile_versions "
                "WHERE user_id = ? AND id = ?",
                (user_id, version_id),
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def list_versions(self, user_id: str, limit: int = 10) -> list[dict]:
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT id, content, reason, created_at "
                "FROM assistant_profile_versions "
                "WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def add_version(self, user_id: str, content: str, reason: str = "") -> dict:
        created_at = datetime.now().isoformat(timespec="seconds")
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute(
                "INSERT INTO assistant_profile_versions "
                "(user_id, content, reason, created_at) VALUES (?, ?, ?, ?)",
                (user_id, content, reason, created_at),
            )
            version_id = cur.lastrowid
        return {
            "id": version_id,
            "content": content,
            "reason": reason,
            "created_at": created_at,
        }

    def rollback(
        self, user_id: str, version_id: int, reason: str | None = None
    ) -> dict:
        target = self.get_version(user_id, version_id)
        if target is None:
            raise ValueError(f"版本不存在: {version_id}")
        return self.add_version(
            user_id,
            target["content"],
            reason or f"rollback to v{version_id}",
        )
