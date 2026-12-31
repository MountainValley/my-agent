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
    assert a == b and a.kwargs["allow_write"] is True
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
    # 旧存档中的确认偏好不能污染模型上下文，追加操作时也要能通过严格校验。
    with core_db.transaction() as db:
        db.execute("""UPDATE scene_archives SET pages=jsonb_set(pages,'{0,direct_add}','true')
                      WHERE user_id='alice'""")
    assert archive.load("alice") == data
    binding["version"] = 2
    archive.save("alice", ScenePatch(revision=1, **page, changes=[{"op": "update", "target": "p", "text": "好"}]))
    saved = archive.load("alice")["pages"][0]
    assert saved["binding"] == binding and len(saved["changes"]) == 1
    assert "direct_add" not in saved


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
    # 使用服务账号允许的 INSERT 模拟清理后仍保留的回执。
    with store.transaction() as db:
        db.execute(
            """INSERT INTO platform.receipts(workspace_id,user_id,request_id,signature,result)
               VALUES (%s,%s,%s,%s,'null'::jsonb)""",
            (add.binding.workspace, user, add.request_id, request_signature(add)),
        )
    with pytest.raises(ValueError, match="已过期"):
        store.invoke(user, add, allow_write=True)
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
    with pytest.raises(ValueError, match="只允许读取"):
        store.invoke(owner, add)
    with pytest.raises(ValueError, match="只允许读取"):
        store.invoke(owner, call(one, "add", body=value))
    assert store.invoke(owner, call(two))["rows"] == []
    first = store.invoke(owner, add, allow_write=True)
    assert store.invoke(owner, add, allow_write=True) == first
    assert store.invoke(owner, call(two))["rows"] == [{"id": 1, "body": value}]
    assert store.invoke(owner, call(one))["rows"] == []
    add.args["body"] = "内容已变"
    with pytest.raises(ValueError, match="标识"):
        store.invoke(owner, add, allow_write=True)
    with pytest.raises(ValueError, match="无法访问"):
        store.invoke("visitor", call(two))
    with pytest.raises(ValueError, match="共享"):
        store.member(owner, personal, "visitor", "viewer")
    store.member(owner, shared, "visitor", "viewer")
    assert store.invoke("visitor", call(two))["rows"] == first["rows"]
    with pytest.raises(ValueError, match="只有读取"):
        store.invoke("visitor", add, allow_write=True)
    detail = store.describe("visitor", shared, "inventory")
    assert "sql" not in detail["applications"][0]["operations"][0]
    assert "物品名称" in str(detail["tables"])
    store.member(owner, shared, "visitor", "member")
    assert store.invoke("visitor", add, allow_write=True)["count"] == 1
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
    contract = store.contract(user, call(old).binding)
    assert contract["stale"] and contract["latest_binding"] == new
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
    with pytest.raises(ValueError, match="200"):
        store.invoke(user, req, allow_write=True)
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
    browser = Mock(return_value={"ok": True, "active": "home", "completed": 0, "binding": binding,
                                 "persisted": True, "place": "home", "revision": 1})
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
        headers = {"X-Scene-Request": "read", "origin": "http://testserver"}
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
        assert client.post(url, headers=headers, json=req).status_code == 403
        for key in ("confirm", "allow_write"):
            assert client.post(url, headers=headers, json={**req, key: True}).status_code == 422
        assert store.invoke(user, call(binding))["rows"] == []
        action = {**headers, "X-Scene-Request": "action"}
        first = client.post(url, headers=action, json=req)
        assert first.status_code == 200 and first.json()["count"] == 1
        assert "confirmation" not in first.json()
        assert client.post(url, headers=action, json=req).json() == first.json()
        assert store.invoke(user, call(binding))["count"] == 1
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
        return store.invoke(user, req, allow_write=True)

    with pytest.raises(ValueError):
        write("link", id=4, labels={}, active=True)
    write("add", body="书")
    write("link", id=1, labels={"v": 1}, active=True)
    assert store.invoke(user, call(b, "report"))["rows"] == [{"body": "书", "total": 1}]
    assert write("change")["rows"] == [{"labels": {"v": 1}}]
    assert write("remove")["count"] == 1


def live(user, message, binding=None, **kw):
    current = {"id": "home", "title": "工作台", "binding": binding}
    return SceneRequest(user_id=user, message=message, world={
        "version": "v1", "revision": 1, "summary": "工作台", "current": current,
    }, **kw)


def reply(answer, **kw):
    return FakeMessage(tool_call("final", "respond_to_user", {"answer": answer, **kw}))


def attached(binding, count=0):
    return {"ok": True, "active": "home", "place": "home", "completed": count,
            "binding": binding, "persisted": True, "revision": 2}


@pytest.mark.parametrize("operation", ["items", "unpublished"])
def test_scene_action_checks_declared_operation_on_current_binding(store, core_db, operation):
    user = uuid4().hex
    binding = store.publish(user, store.create(user), initial())
    op = {"op": "define", "name": "list", "uses": [operation], "persist": True,
          "code": f"scene.listen('button', 'click', () => scene.invoke('{operation}'))"}
    plan = {"ops": [op], "expected": [{"target": "button", "check": "listens", "property": "click"}]}
    replies = [reply("完成", scene=plan)]
    if operation == "unpublished":
        replies.append(reply("未能修改"))
    agent = make_agent(core_db, replies)
    agent.enable_workspaces(store)
    browser = Mock(return_value={**attached(binding, 1), "verified": 1})
    result = agent.render_scene(live(user, "给按钮接上查询", binding), browser=browser)
    if operation == "unpublished":
        assert result.scene is None and not browser.called and len(agent.llm.requests) == 2
    else:
        assert result.scene.ops[0].uses == ["items"] and len(agent.llm.requests) == 1
        assert browser.call_args.args[1]["scene"]["ops"] == [op]
    assert store.invoke(user, call(binding))["rows"] == []


def test_dialog_policy_is_part_of_generated_page(store, core_db):
    user = uuid4().hex
    binding = store.publish(user, store.create(user), initial())
    agent = make_agent(core_db, [reply("已调整交互。", scene={"ops": [
        {"op": "create", "html": "<dialog>是否继续？</dialog>"},
    ], "expected": [{"target": "dialog", "check": "exists"}]})])
    agent.enable_workspaces(store)
    browser = Mock(return_value={**attached(binding, 1), "verified": 1})
    result = agent.render_scene(live(user, "提交之前让我确认", binding), browser=browser)
    assert result.recorded and len(agent.llm.requests) == 1
    prompt = agent.llm.requests[0]["messages"][0]["content"]
    assert "<dialog>" in prompt and "取消不调用" in prompt
    assert "个人新增免确认" not in prompt
    assert result.scene.ops[0].html == "<dialog>是否继续？</dialog>"
    assert store.invoke(user, call(binding))["rows"] == []


def test_chat_write_still_requires_current_delegation(store):
    user = uuid4().hex
    binding = store.publish(user, store.create(user), initial())
    ctx = ToolContext(user, [], "看看物品")
    invoke = workspace_tool(store).handler
    result = invoke({"op": "invoke", "binding": binding, "name": "add", "args": {"body": "物品"}}, ctx)
    assert result.failure.code == "authorization" and "本轮" in result.content
    assert not ctx.commits
    result = invoke({"op": "invoke", "binding": binding, "name": "items"}, ctx)
    assert json.loads(result.content)["rows"] == []


def test_dialogue_repairs_unbound_application_without_republishing(store, core_db):
    user = uuid4().hex
    binding = store.publish(user, store.create(user), initial())
    store.invoke(user, call(binding, "add", body="保持原记录"), allow_write=True)
    agent = make_agent(core_db, [reply("已连接", scene={"binding": binding})])
    agent.enable_workspaces(store)
    browser = Mock(return_value=attached(binding))
    request = live(user, "把这里的物品应用接回去")
    request.world.unbound_operations = ["items"]
    result = agent.render_scene(request, browser=browser)
    assert len(agent.llm.requests) == 1
    context = json.dumps(agent.llm.requests[0]["messages"], ensure_ascii=False)
    assert "可绑定应用目录" in context and "inventory" in context and "因缺失绑定" in context
    assert "保持原记录" not in context and "INSERT INTO" not in context
    assert store.catalog(user)["available"][0]["binding"] == binding
    assert result.scene.ops == [] and result.recorded
    assert browser.call_args.args[1]["scene"] == {"binding": binding, "ops": []}
    assert store.catalog("other") is None
    assert store.invoke(user, call(binding))["rows"] == [{"id": 1, "body": "保持原记录"}]
    record, = agent.short_term.debug.page(user)["items"]
    trace = agent.short_term.debug.detail(user, record["id"])["trace"]
    assert next(s for s in trace if s["type"] == "binding")["read"] == "items"


def test_publish_infers_only_current_release_and_checks_receipt(store, core_db):
    user = uuid4().hex
    binding = {"workspace": store.create(user), "app": "inventory", "version": 1}
    text = "创建物品应用"
    agent = make_agent(core_db, [
        FakeMessage(tool_call("pub", "workspace", {
            "op": "publish", "request": text, "release": initial().model_dump(),
        })),
        reply("完成", scene={"ops": [{"op": "create", "html": "<div>组件</div>"}],
                             "expected": [{"target": "div", "check": "visible"}]}),
        reply("完成", scene={"binding": binding, "ops": []}),
    ])
    agent.enable_workspaces(store)
    browser = Mock(return_value={**attached(binding, 1), "verified": 1})
    result = agent.render_scene(live(user, text), browser=browser)
    assert result.scene.binding.app == "inventory"
    assert browser.call_args.args[1]["scene"]["binding"] == binding
    assert len(agent.llm.requests) == 2
    browser.return_value = {**attached(binding), "binding": None}
    result = agent.render_scene(live(user, "接入已有应用"), browser=browser)
    assert result.scene is None and "未确认" in result.answer
    assert agent.short_term.debug.page(user)["items"][0]["status"] == "partial"


def test_binding_rejects_old_version_foreign_user_and_replacement(store, core_db, monkeypatch):
    user = uuid4().hex
    b = store.publish(user, store.create(user), initial())
    monkeypatch.setattr(settings, "agent_max_iterations", 1)
    for owner, old, new in [
        (user, None, {**b, "version": 2}),
        ("other", None, b),
        (user, {**b, "app": "other"}, b),
    ]:
        agent = make_agent(core_db, [reply("完成", scene={"binding": new, "ops": []})])
        agent.enable_workspaces(store)
        browser = Mock()
        result = agent.render_scene(live(owner, "修复连接", old), browser=browser)
        assert not result.scene and not result.incomplete
        browser.assert_not_called()


def test_publish_without_scene_records_recoverable_target(store, core_db):
    user = uuid4().hex
    text = "创建物品应用"
    agent = make_agent(core_db, [
        FakeMessage(tool_call("pub", "workspace", {
            "op": "publish", "request": text, "release": initial().model_dump(),
        })),
        reply("已经可以使用了"),
    ])
    agent.enable_workspaces(store)
    browser = Mock()
    result = agent.render_scene(live(user, text), browser=browser)
    assert result.recorded and not result.incomplete and "未确认连接" in result.answer
    assert agent.short_term.debug.page(user)["items"][0]["status"] == "partial"
    assert "inventory" in agent.short_term.get_recent_messages(user)[-1]["content"]
    browser.assert_not_called()
    memory = agent.short_term
    for _ in range(9):
        memory.save_turn(user, [{"role": "user", "content": "再继续"}])
    saved = memory.scene_work(user, "home", [])
    assert saved["request"] == text and saved["apps"][0]["app"] == "inventory"
    assert saved["failure"] == "delivery_missing"
    assert memory.scene_work(user, "away", saved["apps"]) == memory.scene_work("other", "home", saved["apps"]) == {}
    assert not any("scene_work" in m for m in memory.get_recent_messages(user, 12))


def test_recover_publication_when_final_answer_asks_for_another_read(store, core_db, monkeypatch):
    monkeypatch.setattr(settings, "agent_max_iterations", 2)
    user, text = uuid4().hex, "创建物品应用"
    agent = make_agent(core_db, [
        FakeMessage(tool_call("pub", "workspace", {
            "op": "publish", "request": text, "release": initial().model_dump(),
        })),
        FakeMessage(tool_call("read", "inspect_world", {"kind": "object", "target": "item"})),
    ])
    agent.enable_workspaces(store)
    browser = Mock()
    result = agent.render_scene(live(user, text), browser=browser)
    assert "应用已发布" in result.answer and "页面接入尚未确认" in result.answer
    assert len(agent.llm.requests) == 2
    assert "发布回执" in agent.llm.requests[-1]["messages"][0]["content"]
    assert agent.short_term.debug.page(user)["items"][0]["status"] == "recovered"
    saved = agent.short_term.scene_work(user, "home", [])
    assert saved["failure"] == "delivery_missing" and saved["apps"][0]["version"] == 1
    browser.assert_not_called()


def test_legacy_goal_only_from_accessible_unmounted_publication(core_db):
    memory = make_agent(core_db, []).short_term
    binding = {"workspace": str(uuid4()), "app": "records", "version": 1}
    receipt = json.dumps([{"binding": binding, "op": "publish"}])
    memory.save_turn("one", [{"role": "user", "content": "增加独立小工具"},
                             {"role": "tool", "content": "已提交 " + receipt}])
    assert memory.scene_work("one", "desk", [binding]) == {
        "request": "增加独立小工具", "apps": [binding], "legacy": True,
    }
    assert memory.scene_work("one", "desk", []) == memory.scene_work("two", "desk", [binding]) == {}
    memory.save_turn("one", [{"role": "user", "content": "算了", "scene_work": {"place": "desk", "pending": {}}}])
    assert memory.scene_work("one", "desk", [binding]) == {}


@pytest.mark.parametrize("receipt", ["valid", "missing", "foreign"])
def test_component_uses_own_binding_and_verified_interactions(store, core_db, receipt):
    user = uuid4().hex
    first = store.publish(user, store.create(user), initial())
    owner = "stranger" if receipt == "foreign" else user
    second = store.publish(owner, store.create(owner, "additional"), initial())
    op = {"op": "define", "scope": "details", "name": "openList", "persist": True,
          "code": "scene.panel('show','details'); await scene.invoke('items')"}
    plan = {"ops": [op], "binding": second}
    agent = make_agent(core_db, [reply("完成", scene=plan, work="finish"), reply("未完成")])
    agent.enable_workspaces(store)
    ack = {**attached(first, 1), "verified": 2, "tested": 2}
    if receipt == "valid":
        ack["components"] = [{"index": 0, "binding": second}]
    browser = Mock(return_value=ack)
    result = agent.render_scene(live(user, "加一个单独的组件", first), browser=browser)
    if receipt == "foreign":
        browser.assert_not_called()
        assert not result.scene
    else:
        sent = browser.call_args.args[1]["scene"]
        assert "binding" not in sent and sent["ops"][0]["binding"] == second
        assert sent["ops"][0]["uses"] == sent["ops"][0]["preview_reads"] == ["items"]
        assert [p["kind"] for p in sent["probes"]] == ["toggle", "drag"]
        assert bool(result.scene) == (receipt == "valid")
        assert len(agent.llm.requests) == 1
    assert store.invoke(user, call(first))["rows"] == store.invoke(owner, call(second))["rows"] == []


@pytest.mark.parametrize("attempt", ["same", "another", "write"])
def test_component_retry_keeps_original_access_even_when_uses_was_omitted(store, core_db, attempt):
    user = uuid4().hex
    first = store.publish(user, store.create(user), initial())
    second = store.publish(user, store.create(user, "extra"), initial())
    op = {"op": "define", "persist": True, "name": "view", "scope": "detail",
          "binding": second, "code": "await scene.invoke('items')"}
    updated = dict(op)
    if attempt == "another":
        updated["binding"] = first
    if attempt == "write":
        updated["code"] += "; scene.listen('save','click',()=>scene.invoke('add',{body:'x'}))"
    agent = make_agent(core_db, [
        reply("已处理", scene={"ops": [op]}),
        reply("重试", scene={"ops": [updated], "expected": [{"target": "panel", "check": "visible"}]}),
    ])
    agent.enable_workspaces(store)
    browser = Mock(return_value={**attached(first, 1), "verified": 1,
                                 "components": [{"binding": second, "index": 0}]})
    result = agent.render_scene(live(user, "继续", first), browser=browser)
    assert bool(result.scene) == (attempt == "same")
    assert browser.call_count == int(attempt == "same") and len(agent.llm.requests) == 2


@pytest.mark.parametrize("mode", ["correct", "wider", "foreign", "different", "ambiguous"])
def test_unexecuted_missing_binding_can_only_be_corrected_with_unique_matching_task(store, core_db, mode):
    user = uuid4().hex
    primary = store.publish(user, store.create(user), initial())
    release = initial()
    release.app = "extra"
    release.operations[1].name = "listExtra"
    owner = "another" if mode == "foreign" else user
    other = store.publish(owner, store.create(owner, "second"), release)
    third = store.publish(user, store.create(user, "third"), release)
    apps = [other, third] if mode == "ambiguous" else [other]
    pending = {"request": "新增独立组件", "apps": apps, "failure": "delivery_missing"}
    original = {"op": "define", "name": "display", "persist": True, "code": "await window.scene.invoke('listExtra')"}
    corrected = {**original, "binding": third if mode == "different" else other,
                 "code": "await scene.invoke('listExtra')"}
    if mode == "wider":
        corrected["code"] += "; scene.listen('save','click',()=>scene.invoke('add',{body:'x'}))"
    checks = [{"target": "panel", "check": "visible"}]
    agent = make_agent(core_db, [
        reply("第一次", scene={"ops": [original], "expected": checks}, work="finish"),
        reply("修正", scene={"ops": [corrected], "expected": checks}, work="finish"),
    ])
    agent.enable_workspaces(store)
    agent.short_term.save_turn(user, [{"role": "user", "content": "原始请求",
                                      "scene_work": {"place": "home", "pending": pending}}])
    browser = Mock(return_value={**attached(primary, 1), "verified": 1,
                                 "components": [{"index": 0, "binding": other}]})
    result = agent.render_scene(live(user, "把上一个组件接好", primary), browser=browser)
    assert len(agent.llm.requests) == 2
    assert bool(result.scene) == (mode == "correct")
    assert browser.call_count == int(mode == "correct")
    if mode == "correct":
        sent = browser.call_args.args[1]["scene"]
        assert sent["ops"][0]["uses"] == ["listExtra"] and "binding" not in sent
        assert agent.short_term.scene_work(user, "home", []) == {}
    else:
        assert agent.short_term.scene_work(user, "home", []) == pending


def test_component_archive_keeps_guard_and_removal_clears_it(core_db):
    archive = SceneArchive(core_db)
    binding = {"workspace": str(uuid4()), "app": "sample", "version": 1}
    meta = {"id": "desk", "title": "桌面", "answer": "完成"}
    guard = {"kind": "toggle", "target": "launch", "panel": "box"}
    archive.save("a", SceneSave(revision=0, pages=[{**meta, "scene": {"html": "<article></article>"}}]))
    archive.save("a", ScenePatch(revision=1, **meta, guards=[guard], changes=[{
        "op": "define", "persist": True, "name": "item", "binding": binding, "uses": ["items"],
        "code": "await scene.invoke('items')", "preview_reads": ["items"],
    }]))
    archive.save("a", ScenePatch(revision=2, **meta))
    page = archive.load("a")["pages"][-1]
    assert page["guards"] == [guard] and page["changes"][0]["binding"] == binding
    archive.save("a", ScenePatch(revision=3, **meta, guards=[], changes=[{"op": "remove", "target": "launch"}]))
    assert not archive.load("a")["pages"][-1].get("guards")


@pytest.mark.parametrize("reason", ["malformed", "truncated", "timeout"])
def test_committed_write_is_recovered_and_retry_is_idempotent(store, core_db, reason):
    user = uuid4().hex
    b = store.publish(user, store.create(user), initial())
    text = "登记一件物品"

    def write(body):
        return FakeMessage(tool_call("add", "workspace", {
            "op": "invoke", "binding": b, "name": "add", "args": {"body": body}, "request": text,
        }))

    invalid = reply("误报")
    invalid.tool_calls[0].function.arguments = (
        '{"answer":"误报","scene":{"ops":[{}},{}]}}' if reason == "malformed"
        else '{"answer":"误报","scene":{"html":"<div'
    )
    agent = make_agent(core_db, [write("物品")])
    agent.enable_workspaces(store)
    if reason == "timeout":
        original = agent.llm.chat.completions.create

        def fail(**kwargs):
            if agent.llm.requests:
                raise TimeoutError("private")
            return original(**kwargs)

        agent.llm.chat.completions.create = fail
    else:
        agent.llm._messages.append(invalid)
    req = live(user, text, b, submission_id=uuid4())
    browser = Mock(return_value={"ok": True, "active": "home", "completed": 0})
    result = agent.render_scene(req, browser=browser)
    assert not result.incomplete and result.recorded and result.scene is None
    assert "影响 1 行" in result.answer and "误报" not in result.answer
    assert "重试" not in result.answer
    browser.assert_not_called()
    record, = agent.short_term.debug.page(user)["items"]
    assert record["status"] == "recovered" and record["llm"] == 2
    if reason == "malformed":
        detail = agent.short_term.debug.detail(user, record["id"])
        assert any(t["type"] == "rejected" and "位置" in t["reason"] for t in detail["trace"])
    history = json.dumps(agent.short_term.get_recent_messages(user), ensure_ascii=False)
    assert "写入已提交" in history and "INSERT INTO" not in history and "误报" not in history
    if reason == "timeout":
        agent.llm.chat.completions.create = original
    for value in ["物品", "另一个物品"]:
        agent.llm._messages = [write(value), reply("核对结果")]
        agent.render_scene(req, browser=browser)
    assert store.invoke(user, call(b))["rows"] == [{"id": 1, "body": "物品"}]
    assert agent.short_term.debug.page(user)["items"][0]["status"] == "tool_failed"
    agent.llm._messages = [write("物品"), reply("核对结果")]
    agent.render_scene(live(user, text, b, submission_id=uuid4()), browser=browser)
    assert store.invoke(user, call(b))["count"] == 2


def test_workspace_failures_stop_with_changed_quotes(core_db):
    def publish(request):
        return FakeMessage(tool_call("pub", "workspace", {
            "op": "publish", "request": request, "release": initial().model_dump(),
        }))

    agent = make_agent(core_db, [publish("上轮委托"), publish("其他委托"), publish("继续")])
    store = Mock()
    store.catalog.return_value = None
    agent.enable_workspaces(store)
    browser = Mock(return_value={"ok": True, "active": "home", "completed": 0})
    result = agent.render_scene(live("test", "修复原应用"), browser=browser)
    assert result.recorded and not result.incomplete and "未完成" in result.answer
    assert len(agent.llm.requests) == 3
    assert len(agent.llm.requests[-1]["tools"]) == 1
    store.publish.assert_not_called()
    assert agent.short_term.debug.page("test")["items"][0]["status"] == "tool_failed"


@pytest.mark.parametrize("last_write", [True, False])
def test_final_budget_allows_pending_write_but_stops_inspections(store, core_db, last_write):
    user = uuid4().hex
    b = store.publish(user, store.create(user), initial())
    text = "登记物品"

    def inspect(name):
        return FakeMessage(tool_call(name, "inspect_world", {"kind": "object", "target": name}))

    write = FakeMessage(tool_call("add", "workspace", {
        "op": "invoke", "binding": b, "name": "add", "args": {"body": "物品"}, "request": text,
    }))
    final = FakeMessage()
    if not last_write:
        final.content = json.dumps({"answer": "未完成登记"})
    agent = make_agent(core_db, [
        FakeMessage(tool_call("spaces", "workspace", {"op": "list"})),
        FakeMessage(tool_call("lookup", "workspace", {"op": "describe", "workspace": b["workspace"]})),
        inspect("first"), inspect("second"), write if last_write else inspect("third"), final,
    ])
    agent.enable_workspaces(store)
    browser = Mock(return_value={"ok": True, "source": "页面元素", **attached(b)})
    result = agent.render_scene(live(user, text), browser=browser)
    assert not result.incomplete and result.recorded
    assert len(agent.llm.requests) == 6
    assert "inspect_world" not in [t["function"]["name"] for t in agent.llm.requests[4]["tools"]]
    assert len([c for c in browser.call_args_list if c.args[0] == "inspect"]) == 2
    assert store.invoke(user, call(b))["count"] == int(last_write)
    if last_write:
        assert "写入已提交" in result.answer
    else:
        assert result.answer == "未完成登记"
