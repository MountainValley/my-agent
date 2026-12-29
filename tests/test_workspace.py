"""默认只跑离线测试。RUN_WORKSPACE_TESTS=1 时在真实 PostgreSQL 的回滚事务内测试。"""

import json
import os
from contextlib import nullcontext
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_agent_loop import FakeMessage, make_agent, tool_call

from my_agent.config import settings
from my_agent.scene import SceneRequest
from my_agent.scene_archive import SceneArchive, ScenePatch, SceneSave
from my_agent.tools import ToolContext
from my_agent.workspace.models import Invocation, Operation, Release
from my_agent.workspace.sql import bind, compile_sql
from my_agent.workspace.store import WorkspaceStore, request_signature
from my_agent.workspace.tool import workspace_tool


def operation(query, **params):
    return Operation(
        name="test",
        description="操作",
        sql=query,
        parameters=[{"name": k, "type": v} for k, v in params.items()],
    )


@pytest.mark.parametrize(
    "query",
    [
        "SELECT * FROM platform.workspaces",
        "SELECT (SELECT count(*) FROM public.notes)",
        "SELECT * FROM pg_class",
        "SELECT * FROM notes FOR UPDATE",
        "SELECT 1 INTO another",
        "SELECT now(); SELECT 2",
        "SELECT current_user",
        "SET ROLE postgres",
        "WITH a AS (DELETE FROM t RETURNING *) SELECT * FROM a",
        "SELECT 1::regclass",
        "SELECT custom.lower('value')",
        "SELECT set_config('search_path', 'public', true)",
        "UPDATE notes SET n=1",
        "DELETE FROM notes",
        "SELECT $1",
        "INSERT INTO notes(body) SELECT body FROM foreign_space.notes",
    ],
)
def test_operation_limits(query):
    with pytest.raises(ValueError):
        compile_sql("ws_abc", query, operation(query))


@pytest.mark.parametrize(
    "query",
    [
        "ALTER TABLE t DROP COLUMN amount",
        "DROP TABLE t",
        "CREATE TABLE x AS SELECT * FROM t",
        "CREATE TEMP TABLE x(id int)",
        "CREATE TABLE x(id int references platform.t)",
        "CREATE VIEW v AS SELECT * FROM platform.workspaces",
        "CREATE OR REPLACE VIEW v AS SELECT 1",
        "COMMENT ON TABLE public.x IS 'a'",
        "CREATE TABLE x(id int DEFAULT random())",
        "ALTER TABLE t ADD COLUMN v int, RENAME TO gone",
    ],
)
def test_migration_limits(query):
    with pytest.raises(ValueError):
        compile_sql("ws_abc", query)


def test_qualified_join_and_parameters():
    op = operation(
        "select x.id from x join y on y.id=x.id where x.v=$1 and y.n>$2",
        v="text",
        n="integer",
    )
    sql, kind = compile_sql("ws_abc", op.sql, op)
    assert "ws_abc.x" in sql and "ws_abc.y" in sql and kind == "read"
    assert bind(op, {"n": 2, "v": "a' b"}) == ["a' b", 2]
    for args in ({"n": True, "v": "a"}, {"n": 1}, {"v": "a", "n": 2, "x": 4}):
        with pytest.raises(ValueError):
            bind(op, args)


def test_tool_delegation_and_replay():
    store = Mock()
    store.invoke.return_value = {"rows": []}
    tool = workspace_tool(store)
    ctx = ToolContext("alice", [], "请登记物品")
    assert "$ref" not in json.dumps(tool.parameters)
    for request in ("", "其他人委托"):
        result = tool.handler(
            {"op": "create", "space_name": "team", "request": request}, ctx
        )
        assert not json.loads(result.content)["ok"]
    store.create.assert_not_called()
    req = {
        "op": "invoke",
        "binding": {"workspace": str(uuid4()), "app": "inventory", "version": 1},
        "name": "add",
        "request": "登记物品",
    }
    for _ in range(2):
        assert json.loads(tool.handler(req, ctx).content)["ok"]
    a, b = store.invoke.call_args_list
    assert a.args == b.args and a.args[1].confirm
    assert not tool.replay_intermediate


def test_scene_binding_roundtrip(core_db):
    binding = {"workspace": str(uuid4()), "app": "inventory", "version": 1}
    page = {"id": "home", "title": "家", "answer": "欢迎", "binding": binding}
    archive = SceneArchive(core_db)
    archive.save(
        "alice", SceneSave(revision=0, pages=[{**page, "scene": {"html": "<p>家</p>"}}])
    )
    data = archive.load("alice")
    assert data["pages"][0]["binding"] == binding
    binding["version"] = 2
    archive.save("alice", ScenePatch(revision=1, **page))
    assert SceneArchive(core_db).load("alice")["pages"][0]["binding"] == binding


@pytest.fixture
def store():
    if os.getenv("RUN_WORKSPACE_TESTS") != "1":
        pytest.skip("设置 RUN_WORKSPACE_TESTS=1 启用 PostgreSQL 集成测试")
    dsn = settings.database_dsn.get_secret_value()
    service = WorkspaceStore(dsn)
    pool = service.pool
    try:
        # 每个方法的事务成为独立保存点。最后连同角色和 Schema 一起回滚。
        with pool.connection() as db, db.transaction(force_rollback=True):
            service.pool = Mock()
            service.pool.connection = lambda: nullcontext(db)
            yield service
    finally:
        pool.close()


def initial():
    return Release(
        app="inventory",
        version=0,
        ddl=[
            "CREATE TABLE items(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, body text NOT NULL, created_at timestamptz DEFAULT now())",
            "COMMENT ON COLUMN items.body IS '物品名称'",
            "CREATE INDEX item_idx ON items(body)",
            "CREATE VIEW display AS SELECT id,body FROM items",
        ],
        operations=[
            {
                "name": "add",
                "description": "新增物品",
                "parameters": [{"name": "body", "type": "text"}],
                "sql": "INSERT INTO items(body) VALUES ($1) RETURNING id,body",
            },
            {
                "name": "items",
                "description": "查看物品",
                "sql": "SELECT * FROM display ORDER BY id",
            },
        ],
    )


def call(binding, name="items", **args):
    return Invocation(binding=binding, name=name, args=args, request_id=uuid4())


def test_expired_receipt_cannot_repeat_a_write(store):
    user = "test-" + uuid4().hex
    binding = store.publish(user, store.create(user), initial())
    add = call(binding, "add", body="已执行")
    add.confirm = True
    # 使用服务账号允许的 INSERT 模拟清理后仍保留的回执。
    with store.transaction() as db:
        db.execute(
            """INSERT INTO platform.receipts(workspace_id,user_id,request_id,signature,result)
               VALUES (%s,%s,%s,%s,'null'::jsonb)""",
            (add.binding.workspace, user, add.request_id, request_signature(add)),
        )
    with pytest.raises(ValueError, match="已过期"):
        store.invoke(user, add)
    assert store.invoke(user, call(binding))["rows"] == []


def test_postgres_isolation_permissions_receipts(store):
    owner = "test-" + uuid4().hex
    personal = store.create(owner)
    assert store.create(owner) == personal
    shared = store.create(owner, "共享")
    assert len(store.spaces(owner)) == 2
    one, two = [store.publish(owner, w, initial()) for w in (personal, shared)]
    value = "40% ' $1 盒"
    add = call(two, "add", body=value)
    assert store.invoke(owner, add)["confirmation"] == "新增物品"
    assert store.invoke(owner, call(two))["rows"] == []
    add.confirm = True
    first = store.invoke(owner, add)
    assert store.invoke(owner, add) == first
    assert store.invoke(owner, call(two))["rows"] == [{"id": 1, "body": value}]
    assert store.invoke(owner, call(one))["rows"] == []
    add.args["body"] = "内容已变"
    with pytest.raises(ValueError, match="标识"):
        store.invoke(owner, add)
    with pytest.raises(ValueError, match="无法访问"):
        store.invoke("visitor", call(two))
    with pytest.raises(ValueError, match="共享"):
        store.member(owner, personal, "visitor", "viewer")
    store.member(owner, shared, "visitor", "viewer")
    assert store.invoke("visitor", call(two))["rows"] == first["rows"]
    with pytest.raises(ValueError, match="只有读取"):
        store.invoke("visitor", add)
    detail = store.describe("visitor", shared, "inventory")
    assert "sql" not in detail["applications"][0]["operations"][0]
    assert "物品名称" in str(detail["tables"])
    store.member(owner, shared, "visitor", "member")
    assert store.invoke("visitor", add)["count"] == 1
    with pytest.raises(ValueError, match="管理权限"):
        store.publish("visitor", shared, initial())
    store.member(owner, shared, "visitor", "remove")
    with pytest.raises(ValueError, match="无法访问"):
        store.invoke("visitor", call(two))


def test_postgres_atomic_migration_and_version(store):
    user = uuid4().hex
    w = store.create(user)
    old = store.publish(user, w, initial())
    migration = Release(
        app="inventory",
        version=1,
        ddl=["ALTER TABLE items ADD COLUMN qty integer DEFAULT 0"],
        operations=[operation("SELECT missing FROM items")],
    )
    with pytest.raises(ValueError, match="数据库拒绝"):
        store.publish(user, w, migration)
    assert "qty" not in str(store.describe(user, w)["tables"])
    assert not store.invoke(user, call(old))["rows"]
    migration.operations = [operation("SELECT qty FROM items")]
    new = store.publish(user, w, migration)
    assert new["version"] == 2
    with pytest.raises(ValueError, match="版本"):
        store.publish(user, w, migration)
    with pytest.raises(ValueError, match="版本"):
        store.invoke(user, call(old))
    assert store.invoke(user, call(new))["rows"] == []
    assert "qty" in str(store.describe(user, w)["tables"])


def test_postgres_oversized_write_rolls_back(store):
    user = uuid4().hex
    release = initial()
    release.operations.append(
        operation("INSERT INTO items(body) VALUES " + ",".join(["('a')"] * 201))
    )
    b = store.publish(user, store.create(user), release)
    req = call(b, "test")
    req.confirm = True
    with pytest.raises(ValueError, match="200"):
        store.invoke(user, req)
    assert store.invoke(user, call(b))["count"] == 0


def test_assistant_publishes_and_browser_invokes(store, core_db, monkeypatch):
    user = uuid4().hex
    binding = {"workspace": store.create(user), "app": "inventory", "version": 1}
    message = "做一个物品管理应用"
    agent = make_agent(
        core_db,
        [
            FakeMessage(
                tool_call(
                    "publish",
                    "workspace",
                    {
                        "op": "publish",
                        "release": initial().model_dump(),
                        "request": message,
                    },
                )
            ),
            FakeMessage(
                tool_call(
                    "reply",
                    "respond_to_user",
                    {
                        "answer": "做好了",
                        "scene": {"html": "<p>物品</p>", "binding": binding},
                    },
                )
            ),
        ],
    )
    agent.enable_workspaces(store)
    browser = Mock(return_value={"ok": True, "active": "home", "completed": 0})
    result = agent.render_scene(
        SceneRequest(user_id=user, message=message), browser=browser
    )
    assert result.scene.binding.model_dump(mode="json") == binding
    assert browser.call_args.args[1]["scene"]["binding"] == binding
    assert len(agent.llm.requests) == 2
    with patch("my_agent.agent.Agent", return_value=agent):
        from my_agent import server
    monkeypatch.setattr(server, "agent", agent)
    url = "/workspace/invoke?user_id=" + user
    with TestClient(server.app) as client:
        headers = {"X-Scene-Request": "1", "origin": "http://testserver"}
        req = call(binding, "add", body="桌子").model_dump(mode="json")
        assert client.post(url, json=req).status_code == 403
        assert (
            client.post(
                url, headers={**headers, "origin": "null"}, json=req
            ).status_code
            == 403
        )
        assert (
            client.post(
                url, headers=headers, json={**req, "sql": "select 1"}
            ).status_code
            == 422
        )
        assert "confirmation" in client.post(url, headers=headers, json=req).json()
        assert (
            client.post(url, headers=headers, json={**req, "confirm": True}).json()[
                "count"
            ]
            == 1
        )
        assert (
            client.post(
                url, headers=headers, json=call(binding).model_dump(mode="json")
            ).json()["rows"][0]["body"]
            == "桌子"
        )
        assert len(agent.llm.requests) == 2


def test_bound_scene_can_invoke_without_describing_again(store, core_db):
    user = uuid4().hex
    b = store.publish(user, store.create(user), initial())
    message = "帮我记录书本"
    agent = make_agent(
        core_db,
        [
            FakeMessage(
                tool_call(
                    "add",
                    "workspace",
                    {
                        "op": "invoke",
                        "binding": b,
                        "name": "add",
                        "args": {"body": "书本"},
                        "request": message,
                    },
                )
            ),
            FakeMessage(
                tool_call(
                    "done",
                    "respond_to_user",
                    {"answer": "已记录", "scene": {"ops": []}},
                )
            ),
        ],
    )
    agent.enable_workspaces(store)
    scene = SceneRequest(
        user_id=user,
        message=message,
        world={
            "version": "v1", "revision": 0,
            "summary": "房间",
            "current": {"id": "home", "title": "家", "binding": b},
        },
    )
    agent.render_scene(scene, browser=Mock(return_value={"ok": True, "active": "home", "completed": 0}))
    assert len(agent.llm.requests) == 2
    data = next(
        m["content"]
        for m in agent.llm.requests[0]["messages"]
        if m["content"].startswith("界面上下文")
    )
    assert "新增物品" in data
    assert "INSERT INTO" not in data
    assert store.invoke(user, call(b))["rows"] == [{"id": 1, "body": "书本"}]


def test_real_schema_role_grants(store):
    user = uuid4().hex
    other = store.create(user, "另一个工作区")
    w = store.create(user)
    store.publish(user, w, initial())
    with store.transaction() as db:
        schema = store.access(db, user, w)["schema_name"]
        second = store.access(db, user, other)["schema_name"]
        assert schema == "ws_" + w.replace("-", "")
        for suffix in ("_ddl", "_run"):
            acl = db.execute(
                """
                SELECT has_schema_privilege(%s,%s,'CREATE') AS ddl,
                    has_schema_privilege(%s,'platform','USAGE') AS platform,
                    has_schema_privilege(%s,'core','USAGE') AS core,
                    has_schema_privilege(%s,%s,'USAGE') AS other""",
                (
                    schema + suffix,
                    schema,
                    schema + suffix,
                    schema + suffix,
                    schema + suffix,
                    second,
                ),
            ).fetchone()
            assert acl == {
                "ddl": suffix == "_ddl",
                "platform": False,
                "core": False,
                "other": False,
            }


def test_relation_and_typed_operations(store):
    user = uuid4().hex
    release = initial()
    release.ddl.append(
        "CREATE TABLE links(item_id bigint REFERENCES items(id), labels jsonb, active boolean)"
    )
    release.operations.extend(
        [
            Operation(
                name="link",
                description="保存关联",
                parameters=[
                    {"name": "id", "type": "bigint"},
                    {"name": "labels", "type": "jsonb"},
                    {"name": "active", "type": "boolean"},
                ],
                sql="INSERT INTO links VALUES ($1, $2, $3)",
            ),
            Operation(
                name="report",
                description="统计",
                sql="SELECT i.body, count(*) AS total FROM items i JOIN links l ON l.item_id=i.id WHERE l.active GROUP BY i.body",
            ),
            Operation(
                name="change",
                description="更新",
                sql="UPDATE links SET active=false WHERE item_id=1 RETURNING labels",
            ),
            Operation(
                name="remove",
                description="删除",
                sql="DELETE FROM links WHERE active=false",
            ),
        ]
    )
    b = store.publish(user, store.create(user), release)

    def write(name, **args):
        req = call(b, name, **args)
        req.confirm = True
        return store.invoke(user, req)

    with pytest.raises(ValueError):
        write("link", id=4, labels={}, active=True)
    write("add", body="书")
    write("link", id=1, labels={"v": 1}, active=True)
    assert store.invoke(user, call(b, "report"))["rows"] == [{"body": "书", "total": 1}]
    assert write("change")["rows"] == [{"labels": {"v": 1}}]
    assert write("remove")["count"] == 1
