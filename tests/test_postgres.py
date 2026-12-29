"""核心库按用户加锁，测试不写入业务表。"""

from uuid import uuid4

from my_agent.config import settings
from my_agent.database import Database


def test_transaction_lock_per_user():
    database = Database(settings.database_dsn.get_secret_value(), max_size=2)
    user = uuid4().hex
    query = "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 1))"
    try:
        with database.transaction(user), database.transaction() as peer:
            assert not peer.execute(query, (user,)).fetchone()[0]
            assert peer.execute(query, (uuid4().hex,)).fetchone()[0]
        with database.transaction() as peer:
            assert peer.execute(query, (user,)).fetchone()[0]
    finally:
        database.pool.close()
