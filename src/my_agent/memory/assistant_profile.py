"""助手设定：按用户保存可版本化的设定文本（人设、称呼、语气等）。"""

from my_agent.database import Database, local_time


class AssistantProfileStore:
    """append-only 版本表：最新一条就是当前生效的助手设定。"""

    def __init__(self, database: Database):
        self.db = database

    @staticmethod
    def _row_to_dict(row) -> dict:
        return {
            "id": row[0],
            "content": row[1],
            "reason": row[2],
            "created_at": local_time(row[3]),
        }

    def get_current(self, user_id: str) -> dict | None:
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT id, content, reason, created_at "
                "FROM assistant_profile_versions "
                "WHERE user_id = %s ORDER BY id DESC LIMIT 1",
                (user_id,),
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def get_version(self, user_id: str, version_id: int) -> dict | None:
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT id, content, reason, created_at "
                "FROM assistant_profile_versions "
                "WHERE user_id = %s AND id = %s",
                (user_id, version_id),
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def list_versions(self, user_id: str, limit: int = 10) -> list[dict]:
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT id, content, reason, created_at "
                "FROM assistant_profile_versions "
                "WHERE user_id = %s ORDER BY id DESC LIMIT %s",
                (user_id, limit),
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def add_version(self, user_id: str, content: str, reason: str = "") -> dict:
        with self.db.transaction() as conn:
            row = conn.execute(
                "INSERT INTO assistant_profile_versions (user_id, content, reason) "
                "VALUES (%s, %s, %s) RETURNING id, content, reason, created_at",
                (user_id, content, reason),
            ).fetchone()
        return self._row_to_dict(row)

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
