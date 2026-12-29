"""核心数据与工作区共用连接池。核心表只在明确限定搜索路径的事务内访问。"""

from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

from psycopg import sql
from psycopg.rows import dict_row, tuple_row
from psycopg_pool import ConnectionPool

from my_agent.config import settings


def local_time(value: datetime) -> str:
    # 保持原有时间展示和历史消息格式。
    return (
        value.astimezone(ZoneInfo(settings.timezone))
        .replace(tzinfo=None)
        .isoformat(timespec="seconds")
    )


def new_pool(dsn: str, max_size: int = 6):
    return ConnectionPool(
        dsn,
        min_size=0,
        max_size=max_size,
        timeout=4,
        open=True,
        kwargs={
            "row_factory": dict_row,
            "prepare_threshold": None,
            "connect_timeout": 3,
        },
    )


class Database:
    def __init__(self, dsn: str, schema: str = "core", max_size: int = 6):
        self.pool = new_pool(dsn, max_size)
        self._path = sql.SQL("SET LOCAL search_path = pg_catalog, {}, pg_temp").format(
            sql.Identifier(schema)
        )

    @contextmanager
    def transaction(self, user: str | None = None, *, timeout=4):
        with (
            self.pool.connection(timeout=timeout) as conn,
            conn.transaction(),
            conn.cursor(row_factory=tuple_row) as db,
        ):
            db.execute(self._path)
            if user is not None:
                # 场景保存与计划编辑用同一把用户锁，包括该用户尚无记录时的首次写入。
                db.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 1))", (user,)
                )
            yield db
