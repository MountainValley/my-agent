import json
from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from test_agent_loop import FakeMessage, make_agent, tool_call

from my_agent.scene import Scene, SceneRequest
from my_agent.tools.memory import RECALL_GUIDE


def response(**arguments):
    return FakeMessage(tool_call("response", "respond_to_user", arguments))


def test_opening_uses_current_identity_and_is_read_only(core_db):
    agent = make_agent(
        core_db,
        [
            response(
                answer="今天想画点什么？",
                scene={"html": "<main><p data-answer></p><canvas></canvas></main>"},
                memory_save=["开场不能写入事实"],
            ),
        ],
    )
    agent.profile_store.add_version("a", "称呼我为小宇")
    agent.profile_store.add_version("b", "另一个人的设定")
    history = [{"role": "user", "content": "周末打算去徒步"}]
    agent.short_term.save_turn("a", history)
    agent.short_term.save_turn("b", [{"role": "user", "content": "另一个人的历史"}])
    agent.store.search = Mock(wraps=agent.store.search)
    reply = agent.render_scene(
        SceneRequest(
            user_id=" a ",
            viewport={"width": 390, "height": 844, "input_space": 92},
        ), browser=Mock(return_value={"ok": True, "active": "home", "completed": 0}),
    )

    assert "<canvas>" in reply.scene.html
    assert not reply.recorded
    assert len(agent.llm.requests) == 1
    request = agent.llm.requests[0]
    context = json.dumps(request["messages"], ensure_ascii=False)
    assert "上次回答" not in context
    assert all(RECALL_GUIDE not in (m.get("content") or "") for m in request["messages"])
    assert "search_memory" not in request["tools"][0]["function"]["description"]
    assert "390" in context and "input_space" in context
    assert "称呼我为小宇" in context and "去徒步" in context
    assert "用户偏好靠窗座位" in context and "另一个人" not in context
    assert "2026-01-01T00:00:00" in context and '"score"' in request["messages"][-2]["content"]
    assert agent.store.search.call_args.args[1] == "a"
    assert [tool["function"]["name"] for tool in request["tools"]] == ["respond_to_user"]
    properties = request["tools"][0]["function"]["parameters"]["properties"]
    assert "scene" in properties and "memory_save" not in properties
    assert set(properties["scene"]["properties"]) == {"html"}
    assert properties["scene"]["required"] == ["html"]
    assert agent.short_term.get_recent_messages("a") == history
    assert not agent.store.points and not agent.store.recalled


def test_opening_rejects_unexpected_write_and_recovers_read_only(core_db):
    agent = make_agent(
        core_db,
        [
            FakeMessage(
                tool_call("write", "update_assistant_profile", {"content": "改写"})
            ),
            response(answer="你好", scene={"html": "<main data-answer></main>"}),
        ],
    )
    reply = agent.render_scene(SceneRequest(user_id="a"), browser=Mock(return_value={"ok": True, "active": "home", "completed": 0}))
    assert reply.scene.html == "<main data-answer></main>"
    assert agent.llm.requests[1]["tool_choice"]["function"]["name"] == "respond_to_user"
    assert agent.profile_store.get_current("a") is None
    assert not agent.store.points and not agent.short_term.get_recent_messages("a")


def test_scene_turn_preserves_memory_and_normal_chat_contract(core_db):
    agent = make_agent(
        core_db,
        [
            FakeMessage(
                tool_call(
                    "profile", "update_assistant_profile", {"content": "称呼我为小宇"}
                )
            ),
            response(
                answer="好的，小宇。",
                scene={
                    "html": "<details>更多</details>",
                },
                memory_save=["用户喜欢徒步"],
            ),
            response(answer="普通回答"),
        ],
    )
    req = SceneRequest(
        user_id="a", message="我喜欢徒步，叫我小宇"
    )
    reply = agent.render_scene(req, browser=Mock(return_value={"ok": True, "active": "home", "completed": 0}))
    assert reply.scene.html == "<details>更多</details>"
    assert reply.recorded
    assert "称呼我为小宇" in agent.llm.requests[1]["messages"][0]["content"]
    assert agent.store.points[0].payload["user_id"] == "a"
    assert agent.store.points[0].payload["text"] == "用户喜欢徒步"
    saved = json.dumps(agent.short_term.get_recent_messages("a"), ensure_ascii=False)
    assert req.message in saved and reply.answer in saved
    assert "details" not in saved
    assert not agent.short_term.get_recent_messages("b")

    assert agent.chat("a", "继续") == "普通回答"
    functions = {
        t["function"]["name"]: t["function"] for t in agent.llm.requests[-1]["tools"]
    }
    properties = functions["respond_to_user"]["parameters"]["properties"]
    assert "memory_save" in properties and "scene" not in properties
    assert set(functions) == set(agent.tools.names())


def test_custom_document_is_preserved_without_a_preset():
    html = "<style>body{color:red}</style><canvas></canvas><script>draw()</script>"
    assert Scene.from_tool({"html": html}).model_dump() == {"html": html}
    assert Scene.from_tool("```html\n" + html + "\n```").html == html
    for malformed in [None, {}, {"html": {}}, {"html": "   "}, "x" * 48001]:
        assert Scene.from_tool(malformed) is None


def test_scene_uses_saved_dialogue_once_without_an_extra_model_call(core_db):
    agent = make_agent(core_db, [
        response(answer="出发吧。\n带上那杯热茶。", scene={"html": "<p data-answer></p>"}),
        response(answer="好。", scene={"ops": []}),
    ])
    browser = Mock(return_value={"ok": True, "active": "home", "completed": 0})
    agent.render_scene(SceneRequest(user_id="a", message="出发"), browser=browser)
    agent.render_scene(SceneRequest(
        user_id="a", message="继续", world={
            "version": "v1", "revision": 0,
            "summary": "窗边的小桌\n画面文字 出发吧。\n带上那杯热茶。\n日历\n事件 轻触",
        }
    ), browser=browser)
    assert len(agent.llm.requests) == 2
    messages = json.dumps(agent.llm.requests[-1]["messages"], ensure_ascii=False)
    assert messages.count("带上那杯热茶。") == 1 and "窗边的小桌" in messages
    assert "日历" in messages and "事件 轻触" in messages
    assert "上次回答" not in messages and "previous" not in SceneRequest.model_fields


@pytest.mark.parametrize(
    "request_data",
    [
        {"user_id": "  "},
        {"user_id": "a", "message": "   "},
        {"user_id": "a", "message": "x" * 12001},
    ],
)
def test_scene_rejects_invalid_input(request_data):
    with pytest.raises(ValidationError):
        SceneRequest.model_validate(request_data)


def test_truncated_scene_keeps_complete_answer_without_partial_writes(core_db):
    message = response()
    call = message.tool_calls[0]
    call.function.arguments = (
        '{"answer":"先休息一下","memory_save":["不完整的记忆"],"scene":{"html":"<div'
    )
    agent = make_agent(core_db, [message])
    reply = agent.render_scene(SceneRequest(user_id="a", message="我有点累"), browser=Mock())
    assert reply.answer == "先休息一下" and reply.scene is None
    assert not agent.store.points
    saved = agent.short_term.get_recent_messages("a")
    args = json.loads(saved[1]["tool_calls"][0]["function"]["arguments"])
    assert args == {"answer": "先休息一下"}
