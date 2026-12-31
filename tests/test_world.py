import json
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_agent_loop import FakeMessage, make_agent, tool_call

from my_agent.config import settings
from my_agent.scene import SceneRequest
from my_agent.scene_archive import SceneArchive


def respond(answer, scene, **args):
    return FakeMessage(
        tool_call(
            "reply", "respond_to_user", {"answer": answer, "scene": scene, **args}
        )
    )


def receipt_for(command):
    ack = {"ok": True, "version": command["version"], "id": command["id"]}
    if command["type"] == "apply":
        ack.update(active="room", completed=len(command["payload"]["scene"].get("ops", [])))
    return ack


def live_request():
    return SceneRequest(
        user_id="a",
        message="再来一次",
        world={"version": "v1", "revision": 0, "summary": "对象 hat:g，状态 {次数:1}"},
    )


@pytest.mark.parametrize(
    "offsets, expected",
    [
        ([0, 0], [0]),
        ([0, 5000, 10000], [0, 5000, 10000]),
    ],
)
def test_inspection_leaves_room_for_a_scene_reply(
    core_db, monkeypatch, offsets, expected
):
    monkeypatch.setattr(settings, "agent_max_iterations", 6)
    inspections = [
        FakeMessage(
            tool_call(str(i), "inspect_world", {"kind": "world", "offset": offset})
        )
        for i, offset in enumerate(offsets)
    ]
    agent = make_agent(core_db, [*inspections, respond("看到了", {"ops": []})])
    browser = Mock(return_value={"ok": True, "active": "room", "completed": 0, "source": "最后一段"})
    result = agent.render_scene(live_request(), browser=browser)
    assert result.scene.ops == [] and not result.incomplete
    assert [c.args[1]["offset"] for c in browser.call_args_list[:-1]] == expected
    assert browser.call_args.args[0] == "apply"
    assert len(agent.llm.requests) == len(offsets) + 1
    final = agent.llm.requests[-1]
    assert "最后一段" in final["messages"][-2]["content"]
    assert final["messages"][-1]["content"] == live_request().message
    assert agent.llm.requests[0]["tool_choice"] == "required"
    assert final["tool_choice"] == "required"
    available = {t["function"]["name"]: t["function"] for t in final["tools"]}
    assert "inspect_world" not in available and "search_memory" in available
    assert available["respond_to_user"]["parameters"]["required"] == ["answer"]


def test_repeated_inspections_recover_without_tools_and_allow_repair(
    core_db, monkeypatch, caplog
):
    monkeypatch.setattr(settings, "agent_max_iterations", 6)
    inspections = [
        FakeMessage(
            tool_call(
                f"read{i}", "inspect_world", {"kind": "world", "offset": i * 5000}
            )
        )
        for i in range(4)
    ]
    direct = FakeMessage()
    direct.content = json.dumps(
        {
            "answer": "先试一下",
            "scene": {"ops": [{"op": "call", "name": "unknown"}]},
        },
        ensure_ascii=False,
    )
    agent = make_agent(core_db, [*inspections, direct, respond("看到了", {"ops": []})])
    browser = Mock(
        side_effect=[
            *[
                {"ok": True, "source": f"只读片段{i}", "length": 24000}
                for i in range(3)
            ],
            {"ok": False, "error": "动作不存在"},
            {"ok": True, "active": "room", "completed": 0},
        ]
    )
    result = agent.render_scene(live_request(), browser=browser)
    assert result.answer == "看到了" and result.scene.ops == []
    assert [c.args[0] for c in browser.call_args_list] == ["inspect"] * 3 + [
        "apply"
    ] * 2
    assert len(agent.llm.requests) == 6
    forced, direct_call, repair = agent.llm.requests[3:]
    record, = agent.short_term.debug.page("a")["items"]
    assert record["llm"] == 6 and record["status"] == "ok"
    trace = agent.short_term.debug.detail("a", record["id"])["trace"]
    assert [t["ok"] for t in trace if t["type"] == "apply"] == [False, True]
    assert [t for t in trace if t["type"] == "llm"][4]["content"] == direct.content
    assert "inspect_world" not in {t["function"]["name"] for t in forced["tools"]}
    readings = json.loads(forced["messages"][-2]["content"])["页面检查结果（只读数据）"]
    assert readings[-1]["result"]["remaining_inspections"] == 0
    assert "tools" not in direct_call and "tool_choice" not in direct_call
    assert direct_call["response_format"] == {"type": "json_object"}
    assert [m["role"] for m in direct_call["messages"]] == ["system", "user", "user"]
    assert direct_call["messages"][-1]["content"] == live_request().message
    assert "只读片段2" in direct_call["messages"][1]["content"]
    assert "read3" not in direct_call["messages"][1]["content"]
    assert "动作不存在" in repair["messages"][-1]["content"]
    saved = json.dumps(agent.short_term.get_recent_messages("a"), ensure_ascii=False)
    assert "看到了" in saved and "只读片段" not in saved and "先试一下" not in saved
    assert "10000" in caplog.text and "只读片段" not in caplog.text


def test_world_inspections_share_budget_within_batch_and_skip_equivalent_reads(
    core_db,
):
    agent = make_agent(
        core_db,
        [
            FakeMessage(
                tool_call("a", "inspect_world", {"kind": "world"}),
                tool_call("b", "inspect_world", {"kind": "object", "target": "hat"}),
                tool_call(
                    "c",
                    "inspect_world",
                    {"kind": "world", "target": "body", "offset": 0},
                ),
            ),
            respond("好", {"ops": []}),
            FakeMessage(
                *[
                    tool_call(
                        f"r{i}", "inspect_world", {"kind": "world", "offset": i * 5000}
                    )
                    for i in range(6)
                ]
            ),
            respond("好了", {"ops": []}),
        ],
    )
    browser = Mock(return_value={"ok": True, "active": "room", "completed": 0, "source": "数据"})
    assert agent.render_scene(live_request(), browser=browser).answer == "好"
    assert agent.render_scene(live_request(), browser=browser).answer == "好了"
    assert [c.args[0] for c in browser.call_args_list] == [
        "inspect",
        "inspect",
        "apply",
        "inspect",
        "inspect",
        "inspect",
        "apply",
    ]
    for index in [1, 3]:
        available = {t["function"]["name"] for t in agent.llm.requests[index]["tools"]}
        assert "inspect_world" not in available and "search_memory" in available


def test_repeated_inspections_do_not_loop_or_execute_more_queries(
    core_db, monkeypatch
):
    monkeypatch.setattr(settings, "agent_max_iterations", 6)
    agent = make_agent(
        core_db,
        [
            FakeMessage(
                tool_call(
                    str(i), "inspect_world", {"kind": "world", "offset": i * 5000}
                )
            )
            for i in range(6)
        ],
    )
    browser = Mock(return_value={"ok": True, "active": "room", "completed": 0})
    result = agent.render_scene(live_request(), browser=browser)
    assert result.incomplete and result.scene is None
    assert len(agent.llm.requests) == 5 and browser.call_count == 3
    assert not agent.short_term.get_recent_messages("a")


def test_current_drawing_is_available_for_evaluation_only(core_db):
    agent = make_agent(
        core_db,
        [
            FakeMessage(tool_call("read", "inspect_world", {"kind": "drawing"})),
            respond("两道弯弯的眼睛。", {"ops": []}),
        ],
    )
    request = live_request()
    request.message = "画得怎么样？"
    request.world.summary = "即时像素缩略图\n..##...##.."
    browser = Mock(
        side_effect=[
            {"ok": True, "source": "最近的指针轨迹 10,24 24,19"},
            {"ok": True, "active": "room", "completed": 0},
        ]
    )
    agent.render_scene(request, browser=browser)
    assert "..##...##.." in agent.llm.requests[0]["messages"][-2]["content"]
    assert "10,24" in agent.llm.requests[1]["messages"][-2]["content"]
    saved = json.dumps(agent.short_term.get_recent_messages("a"), ensure_ascii=False)
    assert "两道弯弯的眼睛" in saved
    assert "..##...##.." not in saved and "10,24" not in saved


def test_live_inspect_repair_and_memory_are_scoped_to_one_turn(core_db):
    first = {"op": "call", "name": "missing"}
    fix = {"op": "define", "name": "jump", "code": "scene.state.n++"}
    agent = make_agent(
        core_db,
        [
            FakeMessage(
                tool_call("read", "inspect_world", {"kind": "object", "target": "hat"})
            ),
            respond("第一次尝试", {"ops": [first]}, memory_save=["不要保存的尝试"]),
            respond("接住啦", {"ops": [fix]}, memory_save=["用户喜欢魔术"]),
            respond("普通对话", {"ops": []}),
        ],
    )
    browser = Mock(
        side_effect=[
            {"ok": True, "source": "<g id='secret-node'/>"},
            {"ok": False, "completed": 0, "error": "未注册动作"},
            {"ok": True, "active": "room", "completed": 1},
        ]
    )
    result = agent.render_scene(live_request(), browser=browser)
    assert result.scene.ops[0].code == fix["code"]
    assert [c.args[0] for c in browser.call_args_list] == ["inspect", "apply", "apply"]
    assert browser.call_args.args[1] == {"answer": "接住啦", "scene": {"ops": [{**fix, "uses": []}]}}
    messages = agent.llm.requests[2]["messages"]
    assert [t["function"]["name"] for t in agent.llm.requests[2]["tools"]] == [
        "respond_to_user"
    ]
    context = json.dumps(messages, ensure_ascii=False)
    for value in ["次数:1", "secret-node", "missing", "未注册动作"]:
        assert value in context
    assert [p.payload["text"] for p in agent.store.points] == ["用户喜欢魔术"]
    saved = agent.short_term.get_recent_messages("a")
    assert [m["role"] for m in saved] == ["user", "assistant", "tool"]
    encoded = json.dumps(saved, ensure_ascii=False)
    assert "接住啦" in encoded
    for value in ["次数:1", "secret-node", "第一次尝试", "missing", fix["code"]]:
        assert value not in encoded
    agent.chat("b", "你好")
    assert "inspect_world" not in {
        t["function"]["name"] for t in agent.llm.requests[-1]["tools"]
    }
    assert browser.call_count == 3


def test_opening_requires_full_document_and_never_writes(core_db):
    agent = make_agent(
        core_db,
        [
            respond("还没有页面", {"ops": []}),
            respond(
                "开场啦", {"html": "<div data-answer></div>"}, memory_save=["不能保存"]
            ),
        ],
    )
    browser = Mock(return_value={"ok": True, "active": "room", "completed": 0})
    page = agent.render_scene(SceneRequest(user_id="a"), browser=browser)
    assert page.scene.html == "<div data-answer></div>"
    browser.assert_called_once_with("apply", {"answer": "开场啦", "scene": page.scene.model_dump()})
    assert "inspect_world" not in {
        t["function"]["name"] for t in agent.llm.requests[0]["tools"]
    }
    assert not agent.short_term.get_recent_messages("a")
    assert not agent.store.points


@pytest.mark.parametrize("extra", [{}, {"scene": {"intent": "talk"}}, {"scene": {"ops": []}}])
def test_complete_reply_without_scene_is_talk_without_repair(core_db, extra):
    agent = make_agent(core_db, [FakeMessage(tool_call("r", "respond_to_user", {
        "answer": "接着聊", "memory_save": ["本轮信息"], **extra,
    }))])
    browser = Mock(return_value={"ok": True, "active": "room", "completed": 0})
    result = agent.render_scene(live_request(), browser=browser)
    browser.assert_called_once_with("apply", {"answer": "接着聊", "scene": {"ops": []}})
    assert result.scene.ops == [] and len(agent.llm.requests) == 1
    assert [p.payload["text"] for p in agent.store.points] == ["本轮信息"]


@pytest.mark.parametrize("timeout", [False, True])
def test_talk_failure_keeps_text_and_facts_without_retry(core_db, timeout):
    message = FakeMessage(tool_call("r", "respond_to_user", {
        "answer": "听见了。", "memory_save": ["用户今天回到图书馆"],
    }))
    agent = make_agent(core_db, [message])
    browser = Mock(return_value={"ok": False, "error": "画面不可用"}, side_effect=TimeoutError if timeout else None)
    result = agent.render_scene(live_request(), browser=browser)
    assert result.answer == "听见了。" and result.scene is None and result.recorded
    assert len(agent.llm.requests) == browser.call_count == 1
    assert [p.payload["text"] for p in agent.store.points] == ["用户今天回到图书馆"]


def test_rejected_display_does_not_discard_independent_user_memory(core_db):
    plan = {"ops": [{"op": "remove", "target": "absent", "persist": False}]}
    agent = make_agent(core_db, [respond("已经拿走了。", plan, memory_save=["用户喜欢手写"])])
    browser = Mock(return_value={"ok": False, "error": "目标不存在", "retryable": False})
    reply = agent.render_scene(live_request(), browser=browser)
    assert "没能确认" in reply.answer and reply.scene is None and reply.recorded
    assert len(agent.llm.requests) == browser.call_count == 1
    assert [p.payload["text"] for p in agent.store.points] == ["用户喜欢手写"]
    assert "已经拿走了" not in json.dumps(agent.short_term.get_recent_messages("a"), ensure_ascii=False)


def test_one_existing_repair_then_report_unconfirmed_action(core_db):
    agent = make_agent(
        core_db,
        [
            respond("试一下", {"ops": [{"op": "remove", "target": "absent", "persist": False}]}),
            respond("再试一下", {"ops": [{"op": "call", "name": "missing"}]}),
        ],
    )
    browser = Mock(return_value={"ok": False, "error": "找不到目标"})
    result = agent.render_scene(live_request(), browser=browser)
    assert "没能确认" in result.answer and result.scene is None
    assert len(agent.llm.requests) == 2
    assert browser.call_count == 2
    saved = agent.short_term.get_recent_messages("a")
    assert len(saved) == 3 and "未完成" in saved[-1]["content"]


@pytest.mark.parametrize(
    "invalid",
    [
        {"ops": [{"op": "unknown"}]},
        {"ops": [{"op": "define", "name": "ignored", "run": False, "retain": False}]},
        {"ops": [], "html": "<b>冲突</b>"},
        {"ops": [{"op": "call", "name": "a"}] * 21},
    ],
)
def test_malformed_plan_never_reaches_browser(core_db, invalid):
    agent = make_agent(
        core_db,
        [
            respond("试一下", invalid),
            respond("我在", {"ops": []}),
        ],
    )
    browser = Mock(return_value={"ok": True, "active": "room", "completed": 0})
    result = agent.render_scene(live_request(), browser=browser)
    assert result.scene.ops == []
    browser.assert_called_once_with("apply", {"answer": "我在", "scene": {"ops": []}})


@pytest.fixture
def client(core_db, monkeypatch):
    agent = make_agent(
        core_db,
        [
            FakeMessage(tool_call("read", "inspect_world", {"kind": "world"})),
            respond("没走呀", {"ops": []}),
        ],
    )
    with patch("my_agent.agent.Agent", return_value=agent):
        from my_agent import server
    monkeypatch.setattr(server, "agent", agent)
    monkeypatch.setattr(server, "archive", SceneArchive(agent.db))
    with TestClient(server.app) as test_client:
        yield test_client, agent


def test_archive_survives_reopening_database_and_rejects_stale_writes(
    client, monkeypatch
):
    from my_agent import server

    app, agent = client
    url = "/scene/state?user_id=a"
    assert app.get(url).json() == {"revision": 0, "pages": []}
    place = {
        "id": "room",
        "title": "书房",
        "answer": "好",
        "scene": {"html": "<main id='book'>书</main>"},
        "changes": [
            {"op": "update", "target": "book", "text": "翻开"},
            {"op": "define", "name": "act", "code": "scene.state.n=1", "persist": True},
        ],
    }
    data = {"revision": 0, "pages": [place]}
    assert app.put(url, json=data).json() == {"revision": 1}
    assert app.put(url, json=data).status_code == 409
    data["revision"] = 1
    data["pages"].append({**place, "id": "sea", "title": "海边"})
    assert app.put(url, json=data).json() == {"revision": 2}
    assert app.put(url, json=data).status_code == 409
    monkeypatch.setattr(server, "archive", SceneArchive(agent.db))
    response = app.get(url)
    assert response.headers["cache-control"] == "no-store"
    saved = response.json()
    assert saved["revision"] == 2
    assert [p["id"] for p in saved["pages"]] == ["room", "sea"]
    assert saved["pages"][0]["changes"] == place["changes"]
    assert app.get("/scene/state?user_id=b").json() == {"revision": 0, "pages": []}
    assert not agent.llm.requests and not agent.short_term.get_recent_messages("a")


def test_archive_refuses_local_fields_and_unrequested_replays(client):
    app, _ = client
    url = "/scene/state?user_id=a"
    place = {
        "id": "home",
        "title": "书房",
        "answer": "好",
        "scene": {"html": "<main>家</main>"},
    }
    for invalid in [
        {"fields": {"private": "草稿"}},
        {"changes": [{"op": "call", "name": "jump"}]},
        {"changes": [{"op": "animate"}]},
        {"changes": [{"op": "define", "name": "setup", "code": "scene.state.n=5"}]},
        {"changes": [{"op": "remove", "target": "x", "persist": False}]},
    ]:
        assert (
            app.put(
                url, json={"revision": 0, "pages": [{**place, **invalid}]}
            ).status_code
            == 422
        )
    assert app.get(url).json()["pages"] == []


def test_patch_only_appends_confirmed_changes_to_current_document(client):
    app, agent = client
    url = "/scene/state?user_id=a"
    database = agent.db
    rooms = [
        {"id": key, "title": key, "answer": "hi", "scene": {"html": "<main>" + key + "</main>"}}
        for key in ("home", "coast")
    ]
    app.put(url, json={"revision": 0, "pages": rooms}).raise_for_status()
    original = app.get(url).json()["pages"]
    patch = {"revision": 1, "id": "coast", "title": "海边", "answer": "你好"}
    for invalid in ({"id": "home"}, {"revision": 2}):
        assert app.patch(url, json=patch | invalid).status_code == 409
    assert app.patch("/scene/state?user_id=b", json=patch).status_code == 409
    for invalid in ({"fields": {}}, {"scene": {}}, {"changes": [{"op": "animate"}]},
                    {"changes": [{"op": "call", "name": "once"}]}):
        assert app.patch(url, json=patch | invalid).status_code == 422
    first = {"op": "create", "html": "<p id='note'>one</p>"}
    second = {"op": "update", "target": "note", "text": "two"}
    assert app.patch(url, json=patch | {"changes": [first]}).json() == {"revision": 2}
    assert app.patch(url, json=patch | {"changes": [first]}).status_code == 409
    patch.update(revision=2)
    assert app.patch(url, json=patch | {"changes": [second]}).json() == {"revision": 3}
    # 纯聊天时不允许改写文档，依然要持久化台词并推进版本。
    def contents():
        with database.transaction() as db:
            return db.execute("SELECT place, xmin FROM scene_documents ORDER BY place").fetchall()
    before = contents()
    patch.update(revision=3, answer="聊天")
    assert app.patch(url, json=patch).json() == {"revision": 4}
    assert contents() == before
    expected = {**original[-1], "answer": "聊天", "title": "海边", "changes": [first, second]}
    assert SceneArchive(database).load("a") == {"revision": 4, "pages": [original[0], expected]}
    assert not agent.llm.requests


def test_read_only_inactive_markers_do_not_rewrite_scene(client):
    app, agent = client
    url = "/scene/state?user_id=a"
    place = {"id": "one", "title": "room", "answer": "old", "scene": {"html": "<div>ok</div>"},
             "changes": [{"op": "define", "name": "legacy", "persist": True, "code": "()=>alert(1)"}]}
    app.put(url, json={"revision": 0, "pages": [place]}).raise_for_status()
    state = app.get(url).json()
    assert state["pages"][0].pop("inactive") == [0]
    assert state["revision"] == 1 and state["pages"][0]["changes"] == place["changes"]
    assert SceneArchive(agent.db).load("a") == state


def test_archive_patch_and_capacity_rollback(client):
    app, agent = client
    url = "/scene/state?user_id=a"
    place = {"id": "one", "title": "room", "answer": "old",
             "scene": {"html": "<main>ok</main>"}, "full": False,
             "objects": "book", "appearance": "", "changes": [{"op": "remove", "target": "x"}] * 255}
    app.put(url, json={"revision": 0, "pages": [place]}).raise_for_status()
    assert app.get(url).json()["pages"] == [place]
    patch = {"revision": 1, "id": "one", "title": "room", "objects": "book", "answer": "new"}
    assert app.patch(url, json=patch | {"changes": place["changes"][:2]}).status_code == 422
    assert app.get(url).json() == {"revision": 1, "pages": [place]}
    assert app.patch(url, json=patch).json() == {"revision": 2}
    assert app.get(url).json()["pages"] == [place | {"answer": "new"}]
    assert app.patch(url, json={**patch, "revision": 2,
                               "changes": [{"op": "update", "text": "a" * 280000}]}).status_code == 422
    assert app.get(url).json()["revision"] == 2
    app.put(url, json={"revision": 2, "pages": [place | {"id": "two"}]}).raise_for_status()
    with agent.db.transaction() as db:
        assert db.execute("SELECT place FROM scene_documents").fetchall() == [("two",)]


def test_socket_applies_once_and_waits_for_receipt(client):
    app, agent = client
    with app.websocket_connect(
        "/scene/ws", headers={"Origin": "http://testserver"}
    ) as ws:
        ws.send_json(live_request().model_dump())
        for kind in ["inspect", "apply"]:
            command = ws.receive_json()
            assert command["type"] == kind and command["version"] == "v1"
            assert not agent.short_term.get_recent_messages("a")
            ws.send_json(receipt_for(command))
        assert ws.receive_json() == {
            "type": "done", "recorded": True, "applied": True,
        }
    assert len(agent.short_term.get_recent_messages("a")) == 3


def test_socket_recovers_from_scene_as_tool_without_executing_partial_batch(client):
    app, agent = client
    agent.llm._messages.insert(
        1,
        FakeMessage(
            tool_call("write", "update_assistant_profile", {"content": "错误设定"}),
            tool_call("wrong", "scene", {"ops": [{"op": "remove", "target": "hat"}]}),
            tool_call(
                "premature",
                "respond_to_user",
                {
                    "answer": "提前回答",
                    "memory_save": ["错误记忆"],
                },
            ),
        ),
    )
    with app.websocket_connect("/scene/ws") as ws:
        ws.send_json(live_request().model_dump())
        inspect = ws.receive_json()
        assert inspect["type"] == "inspect"
        ws.send_json(
            {
                "ok": True,
                "id": inspect["id"],
                "version": "v1",
                "source": "有效的页面信息",
            }
        )
        apply = ws.receive_json()
        assert apply["type"] == "apply"
        assert apply["payload"] == {"answer": "没走呀", "scene": {"ops": []}}
        ws.send_json({"ok": True, "id": apply["id"], "version": "v1", "active": "room", "completed": 0})
        assert ws.receive_json() == {
            "type": "done", "recorded": True, "applied": True,
        }
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 1000

    assert len(agent.llm.requests) == 3
    retry = agent.llm.requests[-1]
    assert retry["tool_choice"]["function"]["name"] == "respond_to_user"
    assert "整批均未执行" in retry["messages"][0]["content"]
    assert "有效的页面信息" in retry["messages"][-2]["content"]
    assert agent.profile_store.get_current("a") is None and not agent.store.points
    history = agent.short_term.get_recent_messages("a")
    assert len(history) == 3
    for messages in [retry["messages"], history]:
        encoded = json.dumps(messages, ensure_ascii=False)
        assert (
            "错误设定" not in encoded
            and "提前回答" not in encoded
            and "错误记忆" not in encoded
        )


@pytest.mark.parametrize("name", ["scene", "unavailable_tool"])
def test_unavailable_tool_is_never_treated_as_a_reply(core_db, name):
    invalid = FakeMessage(
        tool_call(
            "bad",
            name,
            {
                "answer": "不要执行",
                "scene": {"ops": [{"op": "remove", "target": "hat"}]},
            },
        )
    )
    direct = FakeMessage()
    direct.content = json.dumps({"answer": "你好", "scene": {"ops": []}})
    agent = make_agent(core_db, [invalid, invalid, direct])
    browser = Mock(return_value={"ok": True, "active": "room", "completed": 0})
    result = agent.render_scene(live_request(), browser=browser)
    assert result.answer == "你好" and not result.incomplete
    browser.assert_called_once_with("apply", {"answer": "你好", "scene": {"ops": []}})
    assert len(agent.llm.requests) == 3
    assert agent.llm.requests[1]["tool_choice"]["function"]["name"] == "respond_to_user"
    assert "tools" not in agent.llm.requests[2]
    assert agent.llm.requests[2]["response_format"] == {"type": "json_object"}


def test_socket_recovers_after_forced_reply_tries_to_inspect_again(client):
    app, agent = client
    direct = FakeMessage()
    direct.content = json.dumps(
        {
            "answer": "接住啦",
            "scene": {"ops": [{"op": "call", "name": "jump"}]},
            "memory_save": ["用户喜欢魔术"],
        },
        ensure_ascii=False,
    )
    agent.llm._messages = [
        *[
            FakeMessage(
                tool_call(
                    f"r{i}",
                    "inspect_world",
                    {
                        "kind": "object",
                        "target": f"item{i}",
                    },
                )
            )
            for i in range(4)
        ],
        direct,
    ]
    with app.websocket_connect("/scene/ws") as ws:
        ws.send_json(live_request().model_dump())
        for index in range(3):
            command = ws.receive_json()
            assert command["type"] == "inspect"
            assert command["payload"]["target"] == f"item{index}"
            ws.send_json(
                {
                    "ok": True,
                    "version": "v1",
                    "id": command["id"],
                    "source": str(index) * 5000,
                }
            )
        command = ws.receive_json()
        assert command["type"] == "apply"
        assert command["payload"]["scene"]["ops"] == [{"op": "call", "name": "jump"}]
        assert not agent.short_term.get_recent_messages("a") and not agent.store.points
        ws.send_json(receipt_for(command))
        assert ws.receive_json() == {
            "type": "done", "recorded": True, "applied": True,
        }
    assert len(agent.llm.requests) == 5
    assert [p.payload["text"] for p in agent.store.points] == ["用户喜欢魔术"]
    history = json.dumps(agent.short_term.get_recent_messages("a"), ensure_ascii=False)
    assert "接住啦" in history and "页面源码" not in history and "jump" not in history


@pytest.mark.parametrize(
    "invalid_final",
    [
        FakeMessage(),
        FakeMessage(tool_call("bad", "scene", {"ops": []})),
        FakeMessage(tool_call("empty", "respond_to_user", {})),
        FakeMessage(
            tool_call("write", "update_assistant_profile", {"content": "不应写入"}),
            tool_call(
                "early",
                "respond_to_user",
                {
                    "answer": "不应显示",
                    "scene": {"ops": []},
                    "memory_save": ["不应保存"],
                },
            ),
        ),
    ],
)
def test_incomplete_turn_closes_normally_and_can_retry(
    client, monkeypatch, invalid_final
):
    monkeypatch.setattr(settings, "agent_max_iterations", 2)
    app, agent = client
    agent.llm._messages.insert(1, invalid_final)
    with app.websocket_connect("/scene/ws") as ws:
        ws.send_json(live_request().model_dump())
        command = ws.receive_json()
        assert command["type"] == "inspect"
        ws.send_json(receipt_for(command))
        done = ws.receive_json()
        assert done["type"] == "done" and done["incomplete"] and not done["applied"]
        assert "重试" in done["answer"]
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 1000
    assert not agent.profile_store.get_current("a")
    assert not agent.short_term.get_recent_messages("a")
    assert not agent.store.points
    with app.websocket_connect("/scene/ws") as ws:
        ws.send_json(live_request().model_dump())
        command = ws.receive_json()
        assert command["type"] == "apply"
        ws.send_json(receipt_for(command))
        assert ws.receive_json() == {
            "type": "done", "recorded": True, "applied": True,
        }
    assert len(agent.short_term.get_recent_messages("a")) == 3


def test_socket_rejects_wrong_origin_and_stale_receipt(client):
    app, agent = client
    with (
        pytest.raises(WebSocketDisconnect),
        app.websocket_connect("/scene/ws", headers={"Origin": "https://other.invalid"}),
    ):
        pytest.fail("不允许跨站建立连接")
    with app.websocket_connect("/scene/ws") as ws:
        ws.send_json(live_request().model_dump())
        command = ws.receive_json()
        ws.send_json({"ok": True, "version": "old", "id": command["id"]})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert not agent.short_term.get_recent_messages("a")


def at_sea(message):
    return SceneRequest(
        user_id="a",
        message=message,
        world={
            "version": "active", "revision": 0,
            "summary": "对象 waves:svg",
            "current": {"id": "sea", "title": "海边"},
            "history": [
                {"id": "study", "title": "书房", "objects": "girl, desk, book, window"}
            ],
        },
    )


@pytest.mark.parametrize(
    "request_text", ["回来", "回去吧", "我们回到刚才的地方", "带我回到一开始的房间"]
)
def test_explicit_return_restores_selected_document_in_one_call(
    core_db, request_text
):
    agent = make_agent(core_db, [respond("回来了。", {"intent": "return", "return_to": "study"})])
    browser = Mock(return_value={"ok": True, "active": "study", "restored": "study"})
    reply = agent.render_scene(at_sea(request_text), browser=browser)
    assert reply.scene.return_to == "study"
    browser.assert_called_once_with(
        "apply", {"answer": "回来了。", "scene": {"return_to": "study"}}
    )
    assert (
        "girl, desk, book, window" in agent.llm.requests[0]["messages"][-2]["content"]
    )
    spec = next(
        t["function"]
        for t in agent.llm.requests[0]["tools"]
        if t["function"]["name"] == "respond_to_user"
    )
    schema = spec["parameters"]["properties"]["scene"]
    assert schema["properties"]["return_to"]["enum"] == ["study"]
    assert "intent" not in schema["properties"]
    assert len(agent.llm.requests) == 1


def test_stale_confirmation_cannot_turn_into_a_successful_return(core_db):
    agent = make_agent(
        core_db,
        [
            respond("我回来了", {"return_to": "study"}),
            respond(
                "已经在书房了", {"html": "<main>替代品</main>"}, memory_save=["已到达"]
            ),
        ],
    )
    browser = Mock(return_value={"ok": True, "active": "sea", "restored": "sea"})
    result = agent.render_scene(at_sea("回来"), browser=browser)
    assert result.scene is None and "没能确认" in result.answer
    assert len(agent.llm.requests) == 1
    assert all(
        c.args[1]["scene"] == {"return_to": "study"} for c in browser.call_args_list
    )
    history = json.dumps(agent.short_term.get_recent_messages("a"), ensure_ascii=False)
    assert "已经在书房了" not in history and "替代品" not in history
    assert not agent.store.points


def test_return_intent_can_be_inferred_from_id(core_db):
    agent = make_agent(core_db, [respond("书还在窗边呢", {"return_to": "study"})])
    browser = Mock(return_value={"ok": True, "active": "study", "restored": "study"})
    result = agent.render_scene(at_sea("回书房看看那本书"), browser=browser)
    assert result.scene.return_to == "study"
    assert browser.call_count == len(agent.llm.requests) == 1


@pytest.mark.parametrize(
    "text", ["等我回来", "不要回去", "我回来了", "你什么时候回来？", "我们回来了",
             "带我去看海的那次你还记得吗", "回来"]
)
def test_mentioning_return_does_not_leave_the_scene(core_db, text):
    agent = make_agent(core_db, [respond("回来了？（她坐在桌边）", {"intent": "talk", "ops": []})])
    browser = Mock(return_value={"ok": True, "completed": 0, "active": "sea"})
    assert agent.render_scene(at_sea(text), browser=browser).scene.ops == []
    assert len(agent.llm.requests) == browser.call_count == 1
    reply = next(t["function"] for t in agent.llm.requests[0]["tools"]
                 if t["function"]["name"] == "respond_to_user")
    assert "ops" in reply["parameters"]["properties"]["scene"]["properties"]


@pytest.mark.parametrize("message", ["带我去看海", "带我去一个没去过的地方"])
def test_departure_uses_new_document_in_one_call(core_db, message):
    agent = make_agent(core_db, [
        respond("听，海浪。", {"intent": "enter", "html": "<main id='waves'>海</main>"})
    ])
    request = live_request()
    request.message = message
    browser = Mock(return_value={"ok": True, "active": "shore"})
    result = agent.render_scene(request, browser=browser)
    assert browser.call_count == len(agent.llm.requests) == 1
    assert "waves" in result.scene.html


@pytest.mark.parametrize("plan", [
    {"intent": "enter", "ops": [{"op": "remove", "target": "#desk"}]},
    {"intent": "return", "ops": []},
    {"intent": "return", "return_to": "unknown"},
    {"return_to": "sea"},
    {"intent": "act", "ops": []},
    {"intent": "talk", "html": "<main>覆盖旧页</main>"},
    {"intent": "talk", "ops": [], "expected": [{"target": "desk", "check": "exists"}]},
    {"intent": "act", "ops": [{"op": "call", "name": "go"}],
     "expected": [{"target": "x", "check": "execute"}]},
])
def test_inconsistent_effect_never_executes_or_asks_model_to_retry(core_db, plan):
    agent = make_agent(core_db, [respond("已经到了。", plan, memory_save=["已到达"])])
    browser = Mock()
    result = agent.render_scene(at_sea("回来"), browser=browser)
    assert result.scene is None and "没能确认" in result.answer
    assert len(agent.llm.requests) == 1
    browser.assert_not_called()
    assert not agent.store.points
    saved = json.dumps(agent.short_term.get_recent_messages("a"), ensure_ascii=False)
    assert "已到达" not in saved and "已经到了" not in saved


@pytest.mark.parametrize("receipt", [
    {"completed": 0}, {"completed": True}, {"verified": 0}, {"verified": True},
    {"active": "study"}, {"revision": 4}, {"place": "study"}, {"active": None},
    {"persisted": True}, {"revision": 2**53}, {"ok": False, "rolledBack": True},
])
def test_failed_checks_and_stale_receipts_do_not_replay_or_save(core_db, receipt):
    request = at_sea("试一下")
    request.world.revision = 4
    plan = {"intent": "act", "ops": [{"op": "call", "name": "switch"}],
            "expected": [{"target": "lamp", "property": "enabled", "equals": False}]}
    agent = make_agent(core_db, [respond("好了", plan, memory_save=["错误事实"])])
    browser = Mock(return_value={"ok": True, "active": "sea", "revision": 5,
                                 "completed": 1, "verified": 1, **receipt})
    result = agent.render_scene(request, browser=browser)
    assert not result.scene and "好了" not in result.answer
    assert len(agent.llm.requests) == browser.call_count == 1
    assert not agent.store.points
    log = agent.short_term.debug.page("a")["items"][0]
    assert log["status"] == "partial" and log["llm"] == 1


def test_verified_action_preserves_world_and_does_not_recheck_with_model(client):
    app, agent = client
    request = at_sea("试一下")
    request.world.revision = 7
    plan = {"intent": "act", "ops": [{"op": "call", "name": "switch"}],
            "expected": [{"target": "$state", "property": "enabled", "equals": False}]}
    agent.llm._messages = [respond("好了", plan)]
    with app.websocket_connect("/scene/ws") as ws:
        ws.send_json(request.model_dump())
        command = ws.receive_json()
        assert command["type"] == "apply"
        check, = command["payload"]["scene"]["expected"]
        assert check["equals"] is False and check["check"] == "equals"
        ws.send_json({"id": command["id"], "version": "active", "ok": True,
                      "completed": 1, "verified": 1, "active": "sea", "place": "sea",
                      "revision": 8, "persisted": True})
        assert ws.receive_json() == {"type": "done", "recorded": True, "applied": True}
    assert len(agent.llm.requests) == 1
    assert "$state" not in json.dumps(agent.short_term.get_recent_messages("a"))


def test_talk_patch_hands_off_to_agenda_once_without_rebuilding_scene(client):
    app, agent = client
    agent.enable_planning()
    url = "/scene/state?user_id=a"
    pages = [
        {"id": "study", "title": "书房", "answer": "你好", "scene": {"html": "<main>书</main>"}},
        {"id": "sea", "title": "海边", "answer": "听", "scene": {"html": "<main>海</main>"}},
    ]
    app.put(url, json={"revision": 0, "pages": pages}).raise_for_status()
    baseline = app.get(url).json()["pages"]
    request = at_sea("再聊一会儿")
    request.world.revision = 1
    plan = {"key": "next", "kind": "state", "intent": "继续",
            "trigger": {"after_seconds": 300}, "args": {"value": 1}}
    agent.llm._messages = [respond("好呀", {"ops": []}, planning={"plans": [plan]})]
    with app.websocket_connect("/scene/ws") as ws:
        ws.send_json(request.model_dump())
        command = ws.receive_json()
        assert command["type"] == "apply" and command["payload"]["scene"]["ops"] == []
        update = {"revision": 1, "id": "sea", "title": "海边", "answer": command["payload"]["answer"]}
        receipt = app.patch(url, json=update).json()
        assert receipt == {"revision": 2}
        assert not agent.agenda.view("a")["plans"]
        ws.send_json({"id": command["id"], "version": "active", "ok": True,
                      "active": "sea", "completed": 0, "place": "sea", "persisted": True, **receipt})
        assert ws.receive_json() == {"type": "done", "recorded": True, "applied": True}
    baseline[-1]["answer"] = "好呀"
    assert app.get(url).json() == {"revision": 2, "pages": baseline, "recorded": True}
    assert agent.agenda.poll("a", "sea", 1) == {"stale": True}
    assert not agent.agenda.poll("a", "sea", 2)["probe"]
    task, = agent.agenda.view("a")["plans"]
    assert (task["place"], task["key"]) == ("sea", "next")
    assert len(agent.llm.requests) == 1 and agent.agenda.read("a")["calls"] == []


def test_new_place_cannot_overwrite_an_existing_id(core_db):
    agent = make_agent(core_db, [respond("出发", {"intent": "enter", "html": "<b>new</b>"})])
    browser = Mock(return_value={"ok": True, "active": "sea"})
    assert agent.render_scene(at_sea("再去一个地方"), browser=browser).scene is None
    assert browser.call_count == len(agent.llm.requests) == 1


def test_repair_of_local_action_cannot_replace_world(core_db):
    agent = make_agent(core_db, [
        respond("翻一页", {"intent": "act", "ops": [{"op": "call", "name": "turn"}]}),
        respond("翻好了", {"intent": "enter", "html": "<main>重画</main>"}),
    ])
    browser = Mock(return_value={"ok": False, "error": "动作不存在", "rolledBack": True})
    result = agent.render_scene(at_sea("翻一页"), browser=browser)
    assert result.scene is None and "翻好了" not in result.answer
    assert browser.call_count == 1 and len(agent.llm.requests) == 2


def test_memory_status_distinguishes_new_writes_skips_and_old_candidates(client):
    app, agent = client
    old = respond("answer", {"ops":[]}, memory_save=["earlier fact"])
    agent.short_term.save_turn("a", [old.model_dump()])
    agent.llm._messages = [
        respond("ok", {"ops":[]}, memory_save=["fact text","fact text"]),
    ]
    agent.render_scene(live_request(), browser=Mock(return_value={"ok": True, "active": "room", "completed": 0}))
    agent.store.active_texts = Mock(return_value={"fact text","earlier fact"})
    reply = app.get("/scene/memory-status?user_id=a")
    assert reply.headers["Cache-Control"] == "no-store"
    latest, earlier = reply.json()
    assert latest["candidates"] == 2 and latest["written"] == latest["skipped"] == 1
    assert earlier["written"] is None and earlier["active"] == 1
    assert "fact text" not in reply.text and "earlier fact" not in reply.text
    agent.store.active_texts.assert_called_once_with("a", {"fact text","earlier fact"})
    assert app.get("/scene/memory-status?user_id=b").json() == []


def test_memory_failure_does_not_replay_a_delivered_action(client):
    app, agent = client
    op = {"op": "create", "html": "<li>item</li>"}
    agent.llm._messages = [respond("ok", {"ops": [op], "expected": [{"target": "li", "check": "visible"}]},
                                   memory_save=["new fact"])]
    agent.store.upsert = Mock(side_effect=RuntimeError("private detail"))
    req = at_sea("add")
    req.world.revision = 1
    with app.websocket_connect("/scene/ws") as ws:
        ws.send_json(req.model_dump())
        command = ws.receive_json()
        assert command["payload"]["scene"]["ops"] == [op]
        ws.send_json({"id": command["id"], "version": "active", "ok": True,
                      "completed": 1, "verified": 1, "active": "sea", "place": "sea",
                      "persisted": True, "revision": 2})
        assert ws.receive_json() == {
            "type": "done", "recorded": True, "applied": True,
            "confirmation": "页面已执行 1 项，核验通过 1 项，交互未测试，已存档",
        }
    assert len(agent.llm.requests) == 1
    agent.store.upsert.assert_called_once()
    agent.store.active_texts = Mock(return_value=set())
    row, = app.get("/scene/memory-status?user_id=a").json()
    assert row["candidates"] == 1 and row["written"] is None and row["active"] == 0
    run, = app.get("/debug/runs?user_id=a").json()["items"]
    assert run["status"] == "degraded" and run["answer"] == "ok"
    detail = app.get(f"/debug/runs/{run['id']}?user_id=a")
    assert run["written"] is None and run["skipped"] is None
    assert detail.json()["trace"][-2]["confirmed"] is False
    assert detail.json()["trace"][-1]["stage"] == "memory"
    assert "private detail" not in detail.text
    agent.llm._messages = [respond("ok again", {"ops": []})]
    agent.chat("a", "next")
    history = agent.llm.requests[-1]["messages"][1:-1]
    assert "memory_save" not in json.dumps(history) and "ok" in json.dumps(history)
    assert json.loads(history[-1]["content"])["unconfirmed"] == ["new fact"]


def test_only_last_answer_is_delivered_saved_and_planned(client):
    app, agent = client
    agent.enable_planning()
    place = {"id": "sea", "title": "海边", "answer": "hi", "scene": {"html": "<p>sea</p>"}}
    app.put("/scene/state?user_id=a", json={"revision": 0, "pages": [place]}).raise_for_status()
    agent.llm._messages = [FakeMessage(
        tool_call("discard", "respond_to_user", {
            "answer": "early", "scene": {"return_to": "study"},
            "planning": {"life": {"old": True}}, "memory_save": ["wrong"],
        }),
        tool_call("keep", "respond_to_user", {
            "answer": "final", "scene": {"ops": []},
            "planning": {"life": {"new": True}}, "memory_save": ["right"],
        }),
    )]
    browser = Mock(return_value={"ok": True, "active": "sea", "place": "sea", "revision": 1, "persisted": True, "completed": 0})
    assert agent.render_scene(at_sea("go"), browser=browser).answer == "final"
    browser.assert_called_once_with("apply", {"answer": "final", "scene": {"ops": []}})
    assert len(agent.llm.requests) == 1
    assert agent.agenda.view("a")["life"] == {"new": True}
    assert [p.payload["text"] for p in agent.store.points] == ["right"]
    _, reply, receipt = agent.short_term.get_recent_messages("a")
    call, = reply["tool_calls"]
    assert call["id"] == receipt["tool_call_id"] == "keep"
    assert json.loads(call["function"]["arguments"]) == {"answer": "final", "memory_save": ["right"]}


def test_menu_return_prunes_only_removed_places_on_successful_commit(client):
    from my_agent.scheduler.models import Plan

    app, agent = client
    agent.enable_planning()
    agenda = agent.agenda
    url = "/scene/state?user_id=a"
    places = [{"id": p, "title": p, "answer": "hi", "scene": {"html": "<p>ok</p>"}}
              for p in ("room", "sea")]
    spec = {"kind": "wake", "trigger": {"after_seconds": 300}, "intent": "hi"}
    for i, place in enumerate(places):
        app.put(url, json={"revision": i, "pages": places[:i+1]}).raise_for_status()
        epoch, _ = agenda.begin_turn("a")
        agenda.end_turn("a", epoch, receipt={"place": place["id"], "revision": i+1},
                        planning={"plans": [{**spec, "key": place["id"]}]})
    agenda.control("a", "reminders", "sea", "put", Plan(**{**spec, "kind": "reminder", "key": "sea"}))
    with agenda.edit("a") as (doc, _):
        doc["worlds"] = {"room": {"state": 1}, "sea": {"state": 2}}
    assert app.put(url, json={"revision": 1, "pages": places[:1]}).status_code == 409
    assert set(agenda.read("a")["plans"]) == {"room", "sea"}
    assert app.put(url, json={"revision": 2, "pages": places[:1]}).json() == {"revision": 3}
    doc = agenda.read("a")
    assert set(doc["plans"]) == {"room"} and set(doc["reminders"]) == {"sea"}
    assert doc["worlds"] == {"room": {"state": 1}}
    assert not agent.llm.requests


def test_route_and_plan_cleanup_roll_back_together(client):
    app, agent = client
    agent.enable_planning()
    url = "/scene/state?user_id=a"
    place = {"id": "room", "title": "r", "answer": "hi", "scene": {"html": "<p>ok</p>"}}
    app.put(url, json={"revision": 0, "pages": [place]}).raise_for_status()
    with agent.agenda.edit("a") as (doc, _):
        doc["worlds"]["room"] = {"saved": True}
    sync = agent.agenda.sync_route

    def fail_after_cleanup(*args):
        sync(*args)
        raise RuntimeError("test rollback")

    with patch.object(agent.agenda, "sync_route", fail_after_cleanup), pytest.raises(RuntimeError):
        app.put(url, json={"revision": 1, "pages": [{**place, "id": "other"}]})
    assert app.get(url).json()["revision"] == 1
    assert agent.agenda.read("a")["worlds"]["room"]["saved"]


def test_restored_caption_only_skipped_while_in_recent_history(client, monkeypatch):
    app, agent = client
    monkeypatch.setattr(settings, "short_term_limit", 1)
    url = "/scene/state?user_id=a"
    place = {"id": "here", "title": "屋内", "answer": "听见了", "scene": {"html": "<p data-answer></p>"}}
    app.put(url, json={"revision": 0, "pages": [place]}).raise_for_status()
    turn = [respond("听见了", {"ops": []}).model_dump()]
    agent.short_term.save_turn("b", turn)
    assert not app.get(url).json().get("recorded")
    agent.short_term.save_turn("a", turn)
    assert app.get(url).json()["recorded"]
    agent.short_term.save_turn("a", [respond("再聊", {"ops": []}).model_dump()])
    assert not app.get(url).json().get("recorded")
    assert not agent.llm.requests


def test_debug_runs_survive_restart_and_include_immersive_turns(client):
    from my_agent.memory.short_term import ShortTermMemory

    app, agent = client
    agent.llm._messages = [
        respond("welcome", {"html": "<div>world</div>"}),
        FakeMessage(tool_call("r", "inspect_world", {"kind": "world"})),
        respond("ok", {"ops": []}, memory_save=["new fact", "new fact"]),
        FakeMessage(tool_call("reply", "respond_to_user", {"answer": "ordinary"})),
    ]
    url = "/debug/runs?user_id=a"
    assert app.post("/scene", json={"user_id": "a"}).status_code == 405
    with app.websocket_connect("/scene/ws") as ws:
        ws.send_json({"user_id": "a"})
        command = ws.receive_json()
        assert command["type"] == "apply" and command["payload"]["answer"] == "welcome"
        ws.send_json({"id": command["id"], "ok": True, "version": None, "active": "room"})
        assert ws.receive_json() == {"type": "done", "applied": True, "recorded": False}
    assert not agent.short_term.get_recent_messages("a")
    with app.websocket_connect("/scene/ws") as ws:
        ws.send_json(live_request().model_dump())
        for kind in ["inspect", "apply"]:
            command = ws.receive_json()
            assert command["type"] == kind
            ws.send_json(receipt_for(command))
        assert ws.receive_json() == {"type": "done", "recorded": True, "applied": True}
    response = app.post("/chat", json={"user_id": "a", "message": "ordinary request"})
    assert response.is_success
    agent.short_term = ShortTermMemory(agent.db)
    page = app.get(url)
    assert page.headers["Cache-Control"] == "no-store"
    chat, scene, opening = page.json()["items"]
    assert [chat["source"], scene["source"], opening["source"]] == ["chat", "scene", "opening"]
    assert chat["id"] == int(response.headers["X-Debug-Run-Id"])
    with agent.db.transaction() as db:
        turns = db.execute("SELECT id FROM chat_turns WHERE user_id='a' ORDER BY id").fetchall()
    assert turns == [(scene["turn_id"],), (chat["turn_id"],)]
    assert response.json()["turn_id"] == chat["turn_id"]
    assert opening["turn_id"] is None
    assert chat["message"] == "ordinary request" and chat["answer"] == "ordinary"
    assert agent.short_term.debug.detail("a", chat["id"])["trace"] == response.json()["trace"]
    assert opening["written"] is None and opening["message"] is None
    assert opening["prefetches"] == scene["prefetches"] == 1
    assert opening["active_searches"] == scene["active_searches"] == 0
    assert chat["prefetches"] == chat["active_searches"] == 0
    assert "trace" not in scene and scene["llm"] == 2 and scene["searches"] == 1
    assert scene["written"] == scene["skipped"] == 1
    assert scene["message"] == live_request().message and scene["status"] == "ok"
    detail_url = f"/debug/runs/{scene['id']}"
    assert app.get(detail_url + "?user_id=b").status_code == 404
    assert app.get("/debug/runs?user_id=b").json()["items"] == []
    detail = app.get(detail_url + "?user_id=a")
    assert detail.headers["Cache-Control"] == "no-store"
    assert detail.json()["turn_id"] == scene["turn_id"]
    trace = detail.json()["trace"]
    assert [t["type"] for t in trace] == ["search", "llm", "inspect", "llm", "apply", "save"]
    assert trace[0]["prefetch"] and trace[0]["hits"][0]["id"] == "hit-1"
    assert trace[-2]["receipt"]["ok"]
    assert trace[-1]["written"] == trace[-1]["skipped"] == ["new fact"]
    assert "scene" in json.loads(trace[3]["tool_calls"][0]["arguments"])
    assert app.get(url + "&source=scene").json()["items"] == [scene]
    assert app.get(url + "&limit=1").json() == {"items": [chat], "has_more": True}
    assert app.get(url + f"&before={chat['id']}").json()["items"] == [scene, opening]
    assert app.get(url + f"&after={opening['id']}&limit=1").json() == {
        "items": [scene], "has_more": True
    }
    assert app.get(url + "&after=1&before=3").status_code == 422
    assert len(agent.llm.requests) == 4


def test_debug_legacy_has_unknown_source_and_only_confirmed_counts(client):
    from my_agent.memory.short_term import ShortTermMemory

    app, agent = client
    old = respond("old answer", {"ops": []}, memory_save=["candidate"])
    turn = [{"role": "user", "content": "old message"}, old.model_dump()]
    agent.short_term.save_turn("a", turn)
    saved = agent.short_term.save_turn("a", turn)
    agent.short_term.record_writes(saved, 0, 1)
    with agent.db.transaction() as db:
        db.execute("""
            INSERT INTO debug_runs(user_id,source,created_at,status,turn_id)
            SELECT user_id,'history',created_at,'history',id FROM chat_turns ORDER BY id
        """)
    agent.short_term.save_turn("a", turn)  # 重启不再扫描、补写历史索引。
    for _ in range(2):
        agent.short_term = ShortTermMemory(agent.db)
    latest, earlier = app.get("/debug/runs?user_id=a").json()["items"]
    assert latest["turn_id"] == saved
    assert latest["written"] == 0 and latest["skipped"] == 1
    assert earlier["source"] == "history" and earlier["duration_ms"] is None
    assert earlier["message"] == "old message" and earlier["answer"] == "old answer"
    assert earlier["llm"] is earlier["written"] is None and earlier["candidates"] == 1
    assert agent.short_term.debug.detail("a", earlier["id"])["trace"][0]["messages"] == turn
    assert not agent.llm.requests


def test_debug_failure_isolated_from_chat_and_failed_attempt_visible(client):
    app, agent = client
    agent.llm.chat.completions.create = Mock(side_effect=RuntimeError("private detail"))
    with pytest.raises(RuntimeError):
        agent.render_scene(live_request(), browser=Mock())
    row, = app.get("/debug/runs?user_id=a").json()["items"]
    assert row["status"] == "error" and row["llm"] == 1 and row["written"] is None
    assert row["turn_id"] is None
    detail = app.get(f"/debug/runs/{row['id']}?user_id=a")
    assert detail.json()["trace"][-1] == {"type": "error", "name": "RuntimeError"}
    assert "private detail" not in detail.text
    assert not agent.short_term.get_recent_messages("a")
    agent.llm.chat.completions.create = agent.llm._create
    agent.llm._messages = [respond("still works", {"ops": []})]
    agent.short_term.debug.append = Mock(side_effect=OSError("unavailable"))
    assert agent.render_scene(live_request(), browser=Mock(return_value={"ok": True, "active": "room", "completed": 0})).answer == "still works"
