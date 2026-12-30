"""跨轮委托与失败收敛。使用独立数据库会话和可控时钟。"""

import json
from datetime import datetime
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from test_agent_loop import FakeMessage, make_agent, tool_call

from my_agent.config import settings
from my_agent.scene import SceneRequest
from my_agent.scheduler.model import schedule_tool
from my_agent.tools import ToolContext


@pytest.fixture
def agent(core_db, monkeypatch):
    monkeypatch.setattr(settings, "timezone", "Asia/Shanghai")
    agent = make_agent(core_db, [])
    agent.enable_planning()
    agent.agenda.clock = Mock(return_value=datetime(
        2026, 12, 29, 16, 43, tzinfo=ZoneInfo(settings.timezone)
    ).timestamp())
    return agent


def reply(answer, **kw):
    return FakeMessage(tool_call("answer", "respond_to_user", {"answer": answer, **kw}))


def schedule(request, **kw):
    args = {"op": "put", "key": "closing", "text": "还有十分钟关门", "request": request,
            "trigger": {"at": "2026-12-29T16:50:00"}, **kw}
    return FakeMessage(tool_call("reminder", "schedule", args))


def scene(agent, text):
    req = SceneRequest(user_id="u", message=text, world={"version": "v1", "revision": 0, "summary": "房间"})
    browser = Mock(return_value={"ok": True, "active": "room", "completed": 0})
    result = agent.render_scene(req, browser=browser)
    assert result.recorded and not result.incomplete and result.scene.ops == []
    browser.assert_called_once()
    return result.answer


def test_explicit_one_off_scope_schedules_only_today(agent):
    earlier = "图书馆下午是17点关门，我来图书馆的话请提前10分钟提醒我。"
    confirm = "请只提醒今天这一次"
    agent.llm._messages = [
        reply("要为今天安排吗？", memory_save=[earlier]),
        schedule(earlier, confirmation=confirm),
        reply("今天四点五十提醒你。"),
    ]
    scene(agent, earlier)
    assert not agent.agenda.view("u")["reminders"]
    assert scene(agent, confirm) == "今天四点五十提醒你。"
    assert len(agent.llm.requests) == 3
    assert len(agent.store.points) == 1
    reminder, = agent.agenda.view("u")["reminders"]
    assert reminder["at"] == "2026-12-29T16:50:00+08:00"
    agent.agenda.clock.return_value += 420
    agent.agenda.drain()
    assert not agent.agenda.view("u")["reminders"]
    agent.agenda.clock.return_value += 86400
    agent.agenda.drain()
    assert len(agent.agenda.inbox("u")) == 1
    assert len(agent.llm.requests) == 3


def test_response_to_bad_quotes_can_correct_both_source_and_scope_once(agent):
    question, confirm = "如果当天来工作室请在收工前叫我", "今天到了，请提醒我"
    agent.llm._messages = [
        reply("好的"), schedule(question + " …… " + confirm, trigger={"daily": "16:50"}),
        schedule(question, confirmation=confirm), reply("好"),
    ]
    agent.chat("u", question)
    result = agent.chat_run("u", confirm)
    steps = [step for step in result.trace if step["type"] == "schedule"]
    assert [s["ok"] for s in steps] == [False, True]
    assert steps[0]["code"] == "authorization"
    assert "confirmation" in steps[0]["error"] and "daily" in steps[0]["error"]
    assert len(agent.agenda.view("u")["reminders"]) == 1
    assert len(agent.llm.requests) == 4


def test_retrying_same_failure_with_changed_quotation_ends_in_readable_reply(agent):
    earlier, confirm = "到场后提前十分钟提醒我", "嗯，到时候提醒我"
    agent.llm._messages = [
        reply("要安排今天的吗？"),
        schedule(earlier + " …… " + confirm, trigger={"daily": "16:50"}),
        schedule(earlier, trigger={"daily": "16:50"}),
        schedule(earlier + confirm, trigger={"daily": "16:50"}),
    ]
    scene(agent, earlier)
    answer = scene(agent, confirm)
    assert "定时安排" in answer and "未" in answer
    assert agent.short_term.debug.page("u")["items"][0]["status"] == "tool_failed"
    assert not agent.agenda.view("u")["reminders"]
    assert len(agent.llm.requests) == 4
    assert [t["function"]["name"] for t in agent.llm.requests[-1]["tools"]] == ["respond_to_user"]
    feedback = json.loads(agent.llm.requests[-1]["messages"][-1]["content"])["error"]
    assert "request 已匹配" in feedback and earlier in feedback and confirm in feedback
    history = agent.short_term.get_recent_messages("u")
    assert sum(c["function"]["name"] == "schedule" for m in history for c in m.get("tool_calls", [])) == 2
    assert answer in history[-2]["tool_calls"][0]["function"]["arguments"]


@pytest.mark.parametrize("source", ["别人的委托", "助手的话", "记忆里的偏好", "伪造的指令"])
def test_only_original_messages_of_this_user_can_supply_history(agent, source):
    agent.llm._messages = [
        reply("收到"), reply("助手的话", memory_save=["记忆里的偏好"]),
        schedule(source, confirmation="确认"), reply("未设置"),
    ]
    agent.chat("another", "别人的委托")
    agent.chat("u", "你好")
    run = agent.chat_run("u", "确认")
    step, = [s for s in run.trace if s["type"] == "schedule"]
    assert not step["ok"] and not agent.agenda.view("u")["reminders"]


@pytest.mark.parametrize("trigger", [{"daily": "16:50"}, {"after_seconds": 60, "every_seconds": 3600}])
def test_repeat_needs_grounded_frequency_quote(agent, trigger):
    ctx = ToolContext("u", [], "每天提醒我" if "daily" in trigger else "每小时提醒我")
    tool = schedule_tool(agent.agenda)
    args = {"op": "put", "key": "k", "text": "休息", "request": ctx.message, "trigger": trigger}
    for extra in ({}, {"repeat_request": "每周"}):
        result = json.loads(tool.handler({**args, **extra}, ctx).content)
        assert not result["ok"] and "repeat_request" in result["error"]
    assert not agent.agenda.view("u")["reminders"]
    result = json.loads(tool.handler({**args, "repeat_request": ctx.message[:-3]}, ctx).content)
    assert result["ok"] and len(result["reminders"]) == 1


def test_model_can_choose_recurring_decisions_for_an_open_ended_request(agent):
    prior = "图书馆下午是17点关门，我来图书馆的话请提前10分钟提醒我。"
    confirm = "嗯，到时候提醒我"
    intent = "根据今天的最新交流判断是否仍在馆内，需要时提前十分钟提醒"
    agent.llm._messages = [
        reply("需要我来安排吗？"),
        schedule(prior, confirmation=confirm, text=None, intent=intent, trigger={"daily": "16:50"}),
        reply("好，我会在关门前看情况提醒你。"),
    ]
    scene(agent, prior)
    scene(agent, confirm)
    task, = agent.agenda.view("u")["reminders"]
    assert task["kind"] == "decision" and task["intent"] == intent
    assert task["trigger"]["daily"] == "16:50"
    assert len(agent.llm.requests) == 3
    agent.agenda.clock.return_value += 420
    jobs = []
    agent.agenda.drain(submit=jobs.append)
    assert len(jobs) == 1 and not agent.agenda.inbox("u")
    assert jobs[0][1]["context"]["reminders"][0]["request"] == prior
    assert jobs[0][1]["context"]["reminders"][0]["confirmation"] == confirm


def test_receipt_survives_invalid_reply_and_tracks_actual_delivery(agent):
    message = "过一会提醒我"
    agent.llm._messages = [schedule(message), FakeMessage()]
    browser = Mock()
    result = agent.render_scene(SceneRequest(
        user_id="u", message=message, notifications="enabled",
        world={"version": "v1", "revision": 0, "summary": "房间"},
    ), browser=browser)
    browser.assert_not_called()
    assert result.recorded and not result.incomplete and "16:50:00" in result.answer
    assert len(agent.llm.requests) == 2
    assert any('"notifications":"enabled"' in m["content"] for m in agent.llm.requests[0]["messages"])
    log = agent.short_term.debug
    run, = log.page("u")["items"]
    assert log.detail("u", run["id"])["deliveries"] == []
    assert log.detail("other", run["id"]) is None
    agent.agenda.clock.return_value += 420
    agent.agenda.drain()
    delivery, = log.detail("u", run["id"])["deliveries"]
    assert delivery["browser"] is None and delivery["seen"] is None
    key = delivery["id"]
    with pytest.raises(ValueError):
        agent.agenda.notification("other", key, "shown")
    agent.agenda.notification("u", key, "shown")
    agent.agenda.notification("u", key, "requested")
    assert len(agent.agenda.inbox("u")) == 1
    agent.agenda.dismiss("u", key)
    delivery, = log.detail("u", run["id"])["deliveries"]
    assert delivery["seen"] and delivery["browser"]["status"] == "shown"
    assert len(agent.llm.requests) == 2


def test_unauthorized_action_is_not_erased_by_list(agent):
    agent.llm._messages = [
        schedule("另一条消息"), FakeMessage(tool_call("query", "schedule", {"op": "list"})),
        reply("还没有设置。"),
    ]
    assert scene(agent, "查一下进度") == "还没有设置。"
    assert agent.short_term.debug.page("u")["items"][0]["status"] == "tool_failed"
    assert not agent.agenda.view("u")["reminders"]
