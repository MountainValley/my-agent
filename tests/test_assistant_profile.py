import json

from my_agent.agent import build_system_prompt
from my_agent.config import settings
from my_agent.memory.assistant_profile import AssistantProfileStore
from my_agent.tools import ToolContext
from my_agent.tools.assistant_profile import (
    build_list_assistant_profile_versions_tool,
    build_rollback_assistant_profile_tool,
    build_update_assistant_profile_tool,
)


def invoke(tool, args: dict, user_id: str = "u1"):
    trace = []
    result = tool.handler(args, ToolContext(user_id=user_id, trace=trace))
    return json.loads(result.content), trace


def test_profile_store_is_versioned_append_only(tmp_path):
    store = AssistantProfileStore(str(tmp_path / "profile.db"))

    assert store.get_current("u1") is None

    v1 = store.add_version("u1", "温柔", "初始")
    v2 = store.add_version("u1", "简洁", "用户要求")
    assert store.get_current("u1")["id"] == v2["id"]
    assert [v["id"] for v in store.list_versions("u1")] == [v2["id"], v1["id"]]

    v3 = store.rollback("u1", v1["id"])
    assert v3["content"] == "温柔"
    assert "rollback" in v3["reason"]
    assert len(store.list_versions("u1")) == 3
    assert store.get_version("u1", v1["id"])["content"] == "温柔"
    assert store.get_current("u2") is None


def test_update_tool_enforces_max_chars_and_skips_duplicates(tmp_path):
    store = AssistantProfileStore(str(tmp_path / "profile.db"))
    tool = build_update_assistant_profile_tool(store)

    too_long = "字" * (settings.assistant_profile_max_chars + 1)
    data, trace = invoke(tool, {"content": too_long})
    assert data["ok"] is False
    assert "超过" in data["error"]
    assert store.get_current("u1") is None
    assert trace == []

    data, trace = invoke(tool, {"content": "用温柔的语气", "reason": "用户要求"})
    assert data["ok"] is True
    assert data["unchanged"] is False
    assert data["chars"] == len("用温柔的语气")
    assert store.get_current("u1")["content"] == "用温柔的语气"
    assert trace[-1]["type"] == "profile"
    assert trace[-1]["action"] == "update"

    same_version_id = data["version_id"]
    data, trace = invoke(tool, {"content": " 用温柔的语气 "})
    assert data["ok"] is True
    assert data["unchanged"] is True
    assert data["version_id"] == same_version_id
    assert len(store.list_versions("u1")) == 1
    assert trace == []


def test_list_and_rollback_tools(tmp_path):
    store = AssistantProfileStore(str(tmp_path / "profile.db"))
    update = build_update_assistant_profile_tool(store)
    list_tool = build_list_assistant_profile_versions_tool(store)
    rollback = build_rollback_assistant_profile_tool(store)

    invoke(update, {"content": "版本一", "reason": "初始"})
    invoke(update, {"content": "版本二", "reason": "调整"})

    data, _ = invoke(list_tool, {})
    assert data["current_version_id"] == 2
    assert [v["content"] for v in data["versions"]] == ["版本二", "版本一"]
    assert [v["is_current"] for v in data["versions"]] == [True, False]

    data, trace = invoke(rollback, {"version_id": 1})
    assert data["ok"] is True
    assert data["restored_from"] == 1
    assert data["content"] == "版本一"
    assert data["version_id"] == 3
    assert len(store.list_versions("u1")) == 3
    assert store.get_current("u1")["content"] == "版本一"
    assert trace[-1]["action"] == "rollback"

    missing, _ = invoke(rollback, {"version_id": 999})
    assert missing["ok"] is False


def test_system_prompt_injects_profile_as_low_priority():
    prompt = build_system_prompt(
        profile={"id": 7, "content": "你是一个温柔的助手"}
    )

    assert "当前版本：v7" in prompt
    assert "你是一个温柔的助手" in prompt
    assert "最高优先级的固定规则" in prompt
    assert (
        prompt.index("你是一个温柔的助手")
        < prompt.rindex("不能修改、覆盖或绕过")
    )
    assert "用户尚未设置" in build_system_prompt()
