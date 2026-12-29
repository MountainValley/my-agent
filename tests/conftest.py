import os
from pathlib import Path

import pytest

os.environ.setdefault("OPENAI_API_KEY", "test-key")


@pytest.fixture
def core_db():
    """每个用例专用会话与临时表，搜索路径不包含生产 core。"""
    from my_agent.config import settings
    from my_agent.database import Database

    database = Database(
        settings.database_dsn.get_secret_value(), schema="pg_temp", max_size=1
    )
    try:
        with database.transaction() as db:
            db.execute("SET LOCAL search_path TO pg_temp")
            db.execute((Path(__file__).parents[1] / "scripts/core.sql").read_text())
            assert (
                db.execute(
                    "SELECT relpersistence FROM pg_class WHERE oid='chat_turns'::regclass"
                ).fetchone()[0]
                == "t"
            )
        yield database
    finally:
        database.pool.close()
