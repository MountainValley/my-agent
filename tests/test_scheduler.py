import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_agent_loop import FakeMessage, make_agent, tool_call

from my_agent.config import settings
from my_agent.debug_log import DebugRun
from my_agent.scene import SceneRequest
from my_agent.scene_archive import SceneArchive, SceneSave
from my_agent.scheduler.engine import Agenda, budget
from my_agent.scheduler.model import parse_decision, reflect
from my_agent.scheduler.models import Decision, Plan, Presence, Trigger, local
from my_agent.scheduler.transport import Service


class Clock:
    now = datetime(2026, 12, 24, 13, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()

    def __call__(self):
        return self.now


def save(db, revision=0, *ids):
    data = SceneSave(
        revision=revision,
        pages=[
            {
                "id": place,
                "scene": {"html": "<div id='part'>ok</div>"},
                "title": place,
                "answer": "a",
            }
            for place in ids or ["one"]
        ],
    )
    return SceneArchive(db).save("u", data)


@pytest.fixture
def agenda(core_db, monkeypatch):
    monkeypatch.setattr(settings, "timezone", "Asia/Shanghai")
    clock = Clock()
    db = core_db
    save(db)
    return Agenda(db, clock)


def screen(**kw):
    return Presence.model_validate(
        {
            "place": "one",
            "revision": 1,
            "version": "v1",
            "generation": 1,
            "objects": ["part"],
            "activities": {"show": "visible"},
            **kw,
        }
    )


def plan(key="k", delay=1, **kw):
    return {
        "key": key,
        "intent": key,
        "kind": "action",
        "name": "show",
        "trigger": {"after_seconds": delay},
    } | kw


def install(agenda, *plans):
    epoch, _ = agenda.begin_turn("u")
    agenda.end_turn(
        "u",
        epoch,
        receipt={"revision": 1, "place": "one"},
        planning={"plans": list(plans), "life": {"intentions": ["x"]}},
    )
    assert len(agenda.view("u")["plans"]) == len(plans)


def test_recurring_reminders_survive_downtime_and_concurrent_workers(agenda):
    spec = Plan(
        key="k",
        intent="deadline",
        kind="reminder",
        trigger={"after_seconds": 3, "every_seconds": 60},
    )
    agenda.control("u", "reminders", "k", "put", spec)
    agenda.clock.now += 303
    other = Agenda(agenda.db, agenda.clock)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda a: a.drain(), [agenda, other]))
    (item,) = other.inbox("u")
    assert item["text"] == "deadline" and not other.inbox("someone")
    assert other.read("u")["reminders"]["k"]["due"] == agenda.clock.now + 60
    other.dismiss("someone", item["id"])
    assert other.inbox("u")
    other.dismiss("u", item["id"])
    other.control("u", "reminders", "k", "pause")
    agenda.clock.now += 100
    other.drain()
    assert not agenda.inbox("u")
    other.control("u", "reminders", "k", "cancel")
    assert not agenda.view("u")["reminders"]


def test_triggers_calendar_and_relative(agenda):
    now = agenda.clock()
    daily = Trigger(daily="12:30", weekdays=[1, 2, 3, 4, 5])
    first = daily.next_time(now)
    assert local(first).isoformat() == "2026-12-25T12:30:00+08:00"
    assert local(daily.next_time(first, first)).weekday() == 0
    assert Trigger(at="2026-12-24T05:30:00Z").next_time(now) == now + 1800
    assert Trigger(at="2026-12-24T13:30:00").next_time(now) == now + 1800
    for args in (
        {},
        {"at": "invalid"},
        {"after_seconds": 3, "daily": "16:00"},
        {"after_seconds": 3, "every_seconds": 1},
    ):
        with pytest.raises(ValueError):
            Trigger(**args)


def test_one_lease_resources_dependencies_and_retry(agenda):
    install(
        agenda,
        plan("a", resources=["r"], duration=45),
        plan("b", resources=["r"]),
        plan("c", resources=["other"]),
        plan("missing", requires=["gone"], conflict="skip"),
    )
    agenda.clock.now += 2
    with ThreadPoolExecutor(2) as pool:
        tickets = list(pool.map(lambda _: agenda.claim("u", screen()), range(2)))
    (ticket,) = [t for t in tickets if t]
    assert ticket["keys"] == ["a"]
    assert agenda.confirm("u", ticket, screen(), Decision(), True)
    assert not agenda.confirm("u", ticket, screen(), Decision(), True)
    ticket = agenda.claim("u", screen())
    assert ticket["keys"] == ["c"]
    agenda.confirm("u", ticket, screen(), Decision(), True)
    assert not agenda.claim("u", screen())
    assert list(agenda.read("u")["plans"]) == ["b"]
    agenda.clock.now += 46
    assert agenda.claim("u", screen())["keys"] == ["b"]


def test_recovery_drops_missed_actions_and_keeps_confirmed_state(agenda):
    install(agenda, plan("a", ttl=10), plan("b", kind="state", args={"progress": 2}))
    agenda.clock.now += 3600
    other = Agenda(agenda.db, agenda.clock)
    sync = other.poll("u", "one", 1)
    assert sync["world"] == {} and sync["probe"]
    assert list(other.read("u")["plans"]) == ["b"]
    ticket = other.claim("u", screen())
    assert other.prepare("u", ticket, screen(), Decision())["world"] == {"progress": 2}
    assert agenda.poll("u", "one", 1)["world"] == {}
    other.confirm("u", ticket, screen(), Decision(), True)
    assert agenda.poll("u", "one", 1)["world"] == {"progress": 2}
    assert not agenda.claim("u", screen())
    assert agenda.view("u")["life"] == {"intentions": ["x"]}


def test_no_replay_after_disconnect_or_rejected_activity(agenda):
    install(agenda, plan())
    agenda.clock.now += 3
    assert agenda.claim("u", screen())
    agenda.clock.now += 41
    assert not Agenda(agenda.db, agenda.clock).claim("u", screen())
    assert agenda.view("u")["recent"][-1]["status"] == "unconfirmed"


def test_wrong_place_and_new_input_invalidate_decision(agenda):
    install(agenda, plan(kind="wake", delay=310))
    agenda.clock.now += 315
    assert not agenda.claim("u", screen(place="wrong"))
    ticket = agenda.claim("u", screen())
    assert not agenda.prepare("u", ticket, screen(generation=2), Decision())
    decision = Decision(answer="stale")
    assert save(agenda.db, 1, "one", "two") == 2
    assert agenda.poll("u", "one", 1)["stale"]
    assert not agenda.prepare("u", ticket, screen(), decision)
    assert not agenda.confirm("u", ticket, screen(), decision, True)
    assert not agenda.inbox("u")
    assert not agenda.claim("u", screen(place="two", revision=2))


def test_user_can_interrupt_and_protect_a_reminder(agenda):
    agenda.control(
        "u", "reminders", "k", "put", Plan.model_validate(plan(kind="reminder"))
    )
    install(agenda, plan())
    agenda.clock.now += 2
    ticket = agenda.claim("u", screen())
    epoch, _ = agenda.begin_turn("u")
    assert not agenda.prepare("u", ticket, screen(), Decision())
    agenda.end_turn(
        "u", epoch, receipt={"revision": 1, "place": "one"}, planning={"cancel": ["k"]}
    )
    assert agenda.view("u")["reminders"]
    agenda.drain()
    assert len(agenda.inbox("u")) == 1


def test_events_and_wakeups_share_persistent_budget(agenda):
    install(agenda, plan("a", kind="wake"), plan("b", kind="wake"))
    agenda.clock.now += 2
    assert not agenda.claim("u", screen())
    agenda.clock.now += 305
    ticket = agenda.claim("u", screen())
    assert ticket["keys"] == ["a", "b"]
    assert not agenda.confirm("u", ticket, screen(), Decision(), False)
    doc = Agenda(agenda.db, agenda.clock).read("u")
    now = agenda.clock.now
    assert not budget(doc, now + 899)
    assert budget(doc, now + 900)
    assert not budget({"calls": [now - 3400, now - 2100, now - 1100]}, now)
    assert not budget({"calls": [now - 4000 * i for i in range(1, 13)]}, now)
    assert budget({"calls": [now - 88000]}, now)


def test_idle_polls_coalesce_writes_without_inventing_a_return(agenda):
    install(agenda)
    first = agenda.clock()
    agenda.poll("u", "one", 1)
    def version():
        with agenda.db.transaction() as db:
            return db.execute("SELECT xmin FROM agendas WHERE user_id='u'").fetchone()[0]
    previous = version()
    writes=0
    for i in range(1, 30):
        agenda.clock.now = first + i * 20
        sync = agenda.poll("u", "one", 1)
        assert not sync["probe"] and sync["environment"]["minute"] == i // 3
        current=version()
        writes += current != previous
        previous=current
    assert writes == 1
    assert not agenda.read("u")["calls"]
    last = agenda.clock()
    agenda.clock.now += 1799
    # 在线期间的最后一次有效心跳比最近的落库时间晚，不能提前触发唤醒。
    assert not agenda.poll("u", "one", 1)["probe"]
    assert not agenda.view("u")["pending"]
    agenda.clock.now += 20
    agenda.poll("u", "one", 1)
    agenda.clock.now += 30
    assert agenda.poll("u", "one", 0)["stale"]
    agenda.disconnect("u")
    reopened = Agenda(agenda.db, agenda.clock)
    assert reopened.read("u")["observed"] == last + 1819
    agenda.clock.now = last + 1819 + 1800
    assert not reopened.poll("u", "one", 1)["probe"]
    assert [e["type"] for e in reopened.view("u")["pending"]] == ["presence.returned"]
    assert not reopened.read("u")["calls"]


def test_only_last_tab_disconnect_flushes_valid_heartbeat(agenda):
    install(agenda)
    service = Service(lambda: SimpleNamespace(agenda=agenda))
    app = FastAPI()
    app.include_router(service.router)
    url = "/scene/events?user_id=u"

    def heartbeat(socket):
        socket.send_json({"place": "one", "revision": 1})
        assert socket.receive_json()["probe"] is False

    with TestClient(app) as client:
        with client.websocket_connect(url) as first:
            assert first.receive_json()["type"] == "inbox"
            heartbeat(first)
            with client.websocket_connect(url) as second:
                assert second.receive_json()["type"] == "inbox"
                agenda.clock.now += 20
                heartbeat(second)
            assert agenda.read("u")["observing"]
            agenda.clock.now += 20
            heartbeat(first)
            last = agenda.clock()
            agenda.clock.now += 200
        assert not service.watchers
    state = agenda.read("u")
    assert not state.get("observing")
    assert state["observed"] == last


def test_unflushed_heartbeat_cannot_cause_extra_wakeup_after_crash(agenda):
    install(agenda, plan("back", trigger={"event": "presence.returned"}, kind="wake"))
    agenda.poll("u", "one", 1)
    agenda.clock.now += 280
    agenda.poll("u", "one", 1)
    agenda.clock.now += 1799
    restarted = Agenda(agenda.db, agenda.clock)
    assert not restarted.poll("u", "one", 1)["probe"]
    agenda.clock.now += 65
    assert not restarted.poll("u", "one", 1)["probe"]
    assert not restarted.read("u")["calls"]
    agenda.clock.now += 2100
    assert Agenda(agenda.db, agenda.clock).poll("u", "one", 1)["probe"]


def test_heartbeat_does_not_delay_due_plans_or_repeat_calendar_events(agenda):
    agenda.clock.now += 3570
    install(
        agenda, plan("hour", trigger={"event": "hour.changed"}), plan("timer", delay=5)
    )
    assert agenda.poll("u", "one", 1)["delay"] == 5
    agenda.clock.now += 5
    assert agenda.poll("u", "one", 1)["probe"]
    ticket = agenda.claim("u", screen())
    assert ticket["keys"] == ["timer"]
    assert agenda.confirm("u", ticket, screen(), Decision(), True)
    agenda.clock.now += 25
    assert agenda.poll("u", "one", 1)["probe"]
    ticket = agenda.claim("u", screen())
    assert ticket["keys"] == ["hour"]
    assert agenda.confirm("u", ticket, screen(), Decision(), True)
    assert not Agenda(agenda.db, agenda.clock).poll("u", "one", 1)["probe"]
    assert not agenda.read("u")["calls"]


def test_offline_return_consolidates_events_into_next_chat(agenda):
    install(agenda, plan(trigger={"event": "date.changed"}))
    agenda.clock.now += 43200
    agenda.poll("u", "one", 1)
    ticket = agenda.claim("u", screen())
    assert ticket["kind"] == "action"
    agenda.confirm("u", ticket, screen(), Decision(), True)
    assert not agenda.claim("u", screen())
    agenda.clock.now += 65
    assert agenda.poll("u", "one", 1)["probe"]
    epoch, context = agenda.begin_turn("u")
    assert len(context["pending"]) == 2
    agenda.end_turn("u", epoch, receipt={"revision": 1, "place": "one"})
    agenda.clock.now += 360
    assert not agenda.claim("u", screen())
    assert not agenda.read("u")["calls"]


def test_return_merges_date_and_due_wake_under_one_budget(agenda):
    install(agenda, plan("due", delay=43200, kind="wake"))
    agenda.clock.now += 43200
    assert agenda.poll("u", "one", 1)["probe"]
    here = screen(live_reply=True)
    ticket = agenda.claim("u", here)
    assert ticket["keys"] == ["due"] and ticket["live_reply"]
    assert {e["type"] for e in ticket["context"]["pending"]} == {
        "presence.returned",
        "date.changed",
    }
    assert agenda.confirm("u", ticket, here, Decision(), True)
    agenda.clock.now += 901
    assert not agenda.poll("u", "one", 1)["probe"]
    assert not agenda.view("u")["pending"]
    assert len(agenda.read("u")["calls"]) == 1


def test_short_refresh_and_configured_return_threshold(agenda, monkeypatch):
    monkeypatch.setattr(settings, "autonomous_return_seconds", 2400)
    install(agenda)
    for elapsed in [1, 1800, 2399]:
        agenda.clock.now += elapsed
        assert not agenda.poll("u", "one", 1)["probe"]
        agenda.disconnect("u")
        assert not agenda.view("u")["pending"]
    agenda.clock.now += 2400
    assert agenda.poll("u", "one", 1)["delay"] == 5
    assert agenda.view("u")["pending"][0]["type"] == "presence.returned"


def test_return_is_brief_scoped_and_consumed_on_claim(agenda):
    install(agenda)
    agenda.clock.now += 1800
    sync = agenda.poll("u", "one", 1)
    assert not sync["probe"] and sync["delay"] == 5
    assert not agenda.claim("u", screen())
    agenda.clock.now += 5
    with ThreadPoolExecutor(2) as pool:
        tickets = list(pool.map(lambda _: agenda.claim("u", screen()), range(2)))
    (ticket,) = [t for t in tickets if t]
    assert ticket["returning"] and ticket["kind"] == "wake"
    assert ticket["context"]["pending"][0]["detail"]["elapsed"] == 1800
    # 模型已开始决策后即使断电丢失回执，同一次返回也不重新调用。
    agenda.clock.now += 41
    restarted = Agenda(agenda.db, agenda.clock)
    assert not restarted.poll("u", "one", 1)["probe"]
    assert not restarted.view("u")["pending"]
    assert len(restarted.read("u")["calls"]) == 1


@pytest.mark.parametrize("case", ["expired", "chat", "switched", "paused", "budget"])
def test_no_late_return_greeting(agenda, monkeypatch, case):
    install(agenda)
    agenda.clock.now += 1800
    assert not agenda.poll("u", "one", 1)["probe"]
    place, revision = "one", 1
    if case == "expired":
        agenda.clock.now += 91
    if case == "chat":
        epoch, ctx = agenda.begin_turn("u")
        assert ctx["pending"][0]["type"] == "presence.returned"
        agenda.end_turn("u", epoch)
        agenda.clock.now += 301
    if case == "switched":
        place, revision = "two", save(agenda.db, 1, "two")
    if case == "paused":
        agenda.control("u", "plans", "all", "disable")
        agenda.clock.now += 3600
        agenda.control("u", "plans", "all", "enable")
    if case == "budget":
        monkeypatch.setattr(settings, "autonomous_daily", 0)
    agenda.clock.now += 6
    assert not agenda.poll("u", place, revision)["probe"]
    assert not agenda.claim("u", screen(place=place, revision=revision))
    if case != "budget":
        assert not agenda.view("u")["pending"]
    assert not agenda.read("u")["calls"]


def test_resume_skips_missed_short_action_and_keeps_absolute_state(agenda):
    install(
        agenda,
        plan("gesture", 3580),
        plan("progress", 360, kind="state", args={"n": 2}),
    )
    agenda.control("u", "plans", "all", "disable")
    agenda.clock.now += 3600
    agenda.control("u", "plans", "all", "enable")
    assert agenda.poll("u", "one", 1)["probe"]
    ticket = agenda.claim("u", screen())
    assert ticket["keys"] == ["progress"]
    assert agenda.confirm("u", ticket, screen(), Decision(), True)
    agenda.clock.now += 10
    sync = agenda.poll("u", "one", 1)
    assert sync["world"] == {"n": 2} and not sync["probe"]
    assert not agenda.view("u")["pending"]
    assert not agenda.read("u")["calls"]


def test_preplanned_return_action_needs_no_model(agenda):
    install(agenda, plan(trigger={"event": "presence.returned"}))
    agenda.clock.now += 1800
    assert agenda.poll("u", "one", 1)["probe"]
    ticket = agenda.claim("u", screen())
    assert ticket["kind"] == "action"
    assert agenda.confirm("u", ticket, screen(), Decision(), True)
    agenda.clock.now += 65
    assert not agenda.claim("u", screen())
    assert not agenda.read("u")["calls"]


def test_chat_creates_real_reminder_and_scene_plan(core_db):
    request = "10秒后提醒我测试"
    messages = [
        FakeMessage(
            tool_call(
                "a",
                "schedule",
                {
                    "op": "put",
                    "key": "due",
                    "request": request,
                    "text": "测试",
                    "trigger": {"after_seconds": 10},
                },
            )
        ),
        FakeMessage(tool_call("b", "respond_to_user", {"answer": "ok"})),
        FakeMessage(
            tool_call(
                "c",
                "respond_to_user",
                {
                    "answer": "hi",
                    "scene": {"html": "<div>ok</div>"},
                    "planning": {"plans": [plan()]},
                },
            )
        ),
    ]
    agent = make_agent(core_db, messages)
    agent.enable_planning()
    save(agent.db)
    assert agent.chat("u", request) == "ok"
    assert agent.agenda.view("u")["reminders"][0]["intent"] == "测试"
    browser = Mock(return_value={"ok": True, "active": "one", "place": "one", "revision": 1, "persisted": True})
    agent.render_scene(SceneRequest(user_id="u"), browser=browser)
    assert agent.agenda.view("u")["plans"][0]["key"] == "k"
    assert "planning" not in browser.call_args.args[1]
    assert [t["function"]["name"] for t in agent.llm.requests[-1]["tools"]] == [
        "respond_to_user"
    ]


def mock_service(core_db, agenda, decision):
    agent = make_agent(core_db, [])
    agent.agenda = agenda
    fake = Mock()
    fake.with_options.return_value.chat.completions.create.return_value = (
        SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content=json.dumps(decision)))
            ]
        )
    )
    agent.llm = fake
    service = Service(lambda: agent)
    app = FastAPI(lifespan=service.lifespan)
    app.include_router(service.router)
    return agent, app


@pytest.mark.parametrize(
    "outcome",
    [
        {},
        {"answer": "hi"},
        {"action": "show"},
        {"answer": "hi", "action": "show"},
    ],
)
def test_return_uses_one_autonomous_decision_in_the_restored_place(
    core_db, agenda, outcome
):
    agent, app = mock_service(core_db, agenda, outcome)
    install(agenda, plan("later", 7200))
    archive = SceneArchive(agenda.db)
    original = archive.load("u")
    agenda.clock.now += 1800
    pulse = {"place": "one", "revision": 1}
    here = screen(live_reply=True, summary="current room")
    with (
        TestClient(app) as client,
        client.websocket_connect("/scene/events?user_id=u") as ws,
    ):
        assert ws.receive_json()["type"] == "inbox"
        ws.send_json(pulse)
        assert not ws.receive_json()["probe"]
        agenda.clock.now += 5
        ws.send_json(pulse)
        assert ws.receive_json()["probe"]
        # 用户尚在输入时浏览器可以拒绝观察，不计费、不读取记忆。
        ws.send_json(None)
        assert ws.receive_json()["type"] == "settled"
        assert not agenda.read("u")["calls"]
        agent.llm.with_options.assert_not_called()
        ws.send_json(pulse)
        assert ws.receive_json()["probe"]
        ws.send_json(here.model_dump())
        cmd = ws.receive_json()
        assert cmd["type"] == "execute" and cmd["kind"] == "wake"
        assert cmd.get("answer") == outcome.get("answer")
        assert cmd.get("action") == outcome.get("action")
        assert not {"html", "ops", "scene", "world"} & cmd.keys()
        ws.send_json({"id": cmd["id"], "ok": True, **here.stamp()})
        assert ws.receive_json() == {"type": "settled"}
        for _ in range(3):
            agenda.clock.now += 20
            ws.send_json(pulse)
            assert not ws.receive_json()["probe"]
    create = agent.llm.with_options.return_value.chat.completions.create
    assert create.call_count == 1 and "tools" not in create.call_args.kwargs
    context = json.loads(create.call_args.kwargs["messages"][-1]["content"])
    assert context["events"][0]["type"] == "presence.returned"
    assert context["memories"][0]["text"] == "用户偏好靠窗座位"
    assert context["memories"][0]["score"] == 0.8
    assert context["memories"][0]["created_at"] == "2026-01-01T00:00:00"
    assert (
        context["screen"] == here.summary and context["activities"] == here.activities
    )
    assert archive.load("u") == original and not agenda.inbox("u")
    assert [p["key"] for p in agenda.view("u")["plans"]] == ["later"]
    assert not agent.short_term.get_recent_messages("u") and not agent.store.points
    assert [m["sent"] for m in agenda.view("u")["messages"]] == (
        ["hi"] if "answer" in outcome else []
    )
    (row,) = agent.short_term.debug.page("u")["items"]
    assert row["source"] == "autonomy" and row["llm"] == 1
    trace = agent.short_term.debug.detail("u", row["id"])["trace"]
    assert trace[0]["events"][0]["type"] == "presence.returned"
    assert trace[1]["hits"] == context["memories"]
    assert trace[3]["type"] == "decision"
    assert trace[3]["answer"] == bool(outcome.get("answer"))
    assert trace[3]["action"] == outcome.get("action")


def test_return_sees_all_dated_hits_without_guessing_expiry(core_db, agenda):
    agent, _ = mock_service(core_db, agenda, {})
    install(agenda)
    agenda.clock.now += 3600
    agenda.poll("u", "one", 1)
    agenda.clock.now += 5
    here = screen(activities={})
    ticket = agenda.claim("u", here)
    memory = {
        "created_at": "2026-12-01T10:00:00",
        "text": "当时想安静" + "字" * 240,
        "memory_type": "semantic",
        "status": "active",
        "priority": 2,
        "latestRecallAt": "2026-12-17T12:30:00",
        "reCallCounter": 13,
        "supersedes": ["before"],
        "correction_reason": "changed",
        "extra": "metadata",
    }
    agent.short_term.save_turn("u", [{"role": "user", "content": "上次对话"}])
    agent.store.search = Mock(
        return_value=[
            {"id": i, "score": 0.6543212345, "payload": memory} for i in range(5)
        ]
    )
    run = DebugRun("u", "autonomy", None)
    reflect(agent, run, here, ticket)
    data = json.loads(run.trace[1]["messages"][-1]["content"])
    assert data["memories"] == run.trace[0]["hits"]
    assert len(data["memories"]) == 5
    assert data["memories"][-1] == {**memory, "id": "4", "score": 0.6543212345}
    assert data["recent_user_messages"][0].startswith("[")
    assert data["recent_user_messages"][0].endswith("上次对话")
    agent.store.search.assert_called_once()
    assert not agent.store.recalled


def test_unavailable_activity_keeps_standalone_reply_without_committing_side_effects(
    agenda,
):
    install(agenda)
    previous = agenda.view("u")["life"]
    agenda.clock.now += 1800
    agenda.poll("u", "one", 1)
    agenda.clock.now += 5
    here = screen(live_reply=True, activities={})
    ticket = agenda.claim("u", here)
    trace = []
    decision = parse_decision(
        json.dumps(
            {
                "answer": "hi",
                "action": "chatOnly",
                "args": {"write": True},
                "note": "回到原处",
                "planning": {"life": {"progress": "done"}},
            }
        ),
        here.activities,
        trace,
    )
    cmd = agenda.prepare("u", ticket, here, decision)
    assert not cmd["action"] and not cmd["args"] and cmd["answer"] == "hi"
    assert trace[-1]["blocked"] == "chatOnly" and trace[-1]["note"] == "回到原处"
    assert agenda.confirm("u", ticket, here, decision, True)
    assert agenda.view("u")["life"] == previous
    assert len(agenda.read("u")["calls"]) == 1
    assert not agenda.inbox("u")


def test_only_supported_decision_fields_are_executed():
    silent = []
    decision = parse_decision('{"type":"json_object"}', {}, silent)
    assert not decision.answer and not decision.action and not decision.planning.model_fields_set
    assert silent[0]["type"] == "fallback"
    with pytest.raises(ValueError):
        parse_decision('{"type":"json_object","command":"go"}', {}, [])
    trace = []
    decision = parse_decision('{"type":"json_object","answer":"hello"}', {}, trace)
    assert decision.answer == "hello" and trace[0]["ignored"] == ["type"]
    with pytest.raises(ValueError):
        parse_decision('{"unknown":"command"}', {}, [])
    with pytest.raises(ValueError):
        parse_decision('{"planning":{"plans":[{"kind":"reminder"}]}}', {}, [])


def test_return_interrupted_by_user_does_not_send_or_reschedule(agenda):
    install(agenda)
    here = screen(live_reply=True)
    agenda.clock.now += 1800
    agenda.poll("u", "one", 1)
    agenda.clock.now += 5
    ticket = agenda.claim("u", here)
    decision = Decision(
        answer="late", action="show", planning={"life": {"wrong": True}}
    )
    epoch, _ = agenda.begin_turn("u")
    assert not agenda.prepare("u", ticket, here, decision)
    assert not agenda.confirm("u", ticket, here, decision, True)
    agenda.end_turn("u", epoch)
    agenda.clock.now += 901
    assert not agenda.poll("u", "one", 1)["probe"]
    assert not agenda.inbox("u") and not agenda.view("u")["messages"]
    assert "wrong" not in agenda.view("u")["life"]


def test_service_dispatch_and_single_model_call(core_db, agenda):
    agent, app = mock_service(core_db, agenda, {"answer": "hello", "action": "show"})
    fake = agent.llm
    install(agenda, plan(delay=310, kind="wake"))
    agenda.clock.now += 315
    with (
        TestClient(app) as client,
        client.websocket_connect("/scene/events?user_id=u") as ws,
    ):
        assert ws.receive_json() == {"type": "inbox", "items": []}
        ws.send_json({"place": "one", "revision": 1})
        assert ws.receive_json()["probe"]
        ws.send_json(screen().model_dump())
        cmd = ws.receive_json()
        assert cmd["action"] == "show"
        assert not agenda.inbox("u")
        ws.send_json({"id": cmd["id"], "ok": True, **screen().stamp()})
        packets = [ws.receive_json(), ws.receive_json()]
        assert (
            next(p for p in packets if p["type"] == "inbox")["items"][0]["text"]
            == "hello"
        )
        assert not agent.short_term.get_recent_messages("u")
        assert client.post(
            "/scene/agenda?user_id=u",
            json={"op": "disable", "group": "plans", "key": "all"},
        ).is_success
        assert not client.get("/scene/agenda?user_id=u").json()["enabled"]
    fake.with_options.assert_called_once_with(max_retries=0)
    (record,) = agent.short_term.debug.page("u")["items"]
    assert record["source"] == "autonomy" and record["llm"] == 1
    assert record["answer"] == "hello" and record["status"] == "ok"
    trace = agent.short_term.debug.detail("u", record["id"])["trace"]
    assert [t["type"] for t in trace] == [
        "trigger",
        "llm",
        "decision",
        "execute",
        "confirm",
    ]
    assert trace[-1]["accepted"]
    assert fake.with_options.return_value.chat.completions.create.call_count == 1
    assert (
        "tools"
        not in fake.with_options.return_value.chat.completions.create.call_args.kwargs
    )


def test_environment_extension_and_rollback(agenda):
    install(agenda, plan(trigger={"event": "flag.changed"}, when={"flag": True}))
    agenda.update_environment("u", {"flag": True})
    assert agenda.poll("u", "one", 1)["environment"]["flag"] is True
    assert agenda.claim("u", screen(activities={})) is None
    ticket = agenda.claim("u", screen())
    assert ticket["spec"]["name"] == "show"
    agenda.confirm("u", ticket, screen(), Decision(), True)
    agenda.update_environment("u", {"flag": True})
    assert not agenda.poll("u", "one", 1)["probe"]
    assert "flag" not in agenda.view("other")["environment"]
    with pytest.raises(ValueError):
        agenda.update_environment("u", {"hour": 99})


def test_coalesce_offline_projections_and_dont_store_failure(agenda):
    install(
        agenda,
        plan("early", 60, kind="state", args={"n": 1, "a": "a"}),
        plan("late", 90, kind="state", args={"n": 2}),
        plan("missed", 3500),
    )
    agenda.clock.now += 3600
    ticket = agenda.claim("u", screen())
    assert ticket["keys"] == ["early", "late"]
    cmd = agenda.prepare("u", ticket, screen(), Decision())
    assert cmd["world"] == {"n": 2, "a": "a"}
    assert not agenda.confirm("u", ticket, screen(), Decision(), False)
    assert not agenda.poll("u", "one", 1)["world"]
    assert not agenda.view("u")["plans"]


def test_pause_and_cancel_are_persistent_and_dont_block_reminders(agenda):
    install(agenda, plan())
    agenda.control("u", "plans", "k", "pause")
    agenda.clock.now += 10
    assert not agenda.claim("u", screen())
    agenda.control("u", "plans", "k", "resume")
    ticket = agenda.claim("u", screen())
    agenda.control("u", "plans", "k", "cancel")
    assert not agenda.confirm("u", ticket, screen(), Decision(), True)
    agenda.control("u", "plans", "all", "disable")
    agenda.control(
        "u", "reminders", "a", "put", Plan.model_validate(plan("a", kind="reminder"))
    )
    agenda.clock.now += 3600
    agenda.drain()
    assert agenda.inbox("u") and not agenda.poll("u", "one", 1)["enabled"]
    assert not agenda.claim("u", screen())


def test_no_plan_from_stale_ack_or_newer_epoch(agenda):
    first, _ = agenda.begin_turn("u")
    second, _ = agenda.begin_turn("u")
    agenda.end_turn(
        "u",
        first,
        receipt={"place": "one", "revision": 1},
        planning={"plans": [plan()]},
    )
    agenda.end_turn(
        "u",
        second,
        receipt={"place": "one", "revision": 99},
        planning={"plans": [plan()]},
    )
    assert not agenda.view("u")["plans"]
    install(agenda, plan(requires=["part"]))
    epoch, _ = agenda.begin_turn("u")
    agenda.end_turn(
        "u", epoch, receipt={"place": "one", "revision": 1}, touched=["part"]
    )
    assert not agenda.view("u")["plans"]


def test_scheduler_lifespan_delivers_with_no_active_page(agenda):
    # 启动时计算下次唤醒，新增更早的任务时必须主动唤醒。
    service = Service(lambda: SimpleNamespace(agenda=agenda))
    app = FastAPI(lifespan=service.lifespan)
    app.include_router(service.router)
    with TestClient(app) as client:
        task = Plan.model_validate(plan("one", kind="reminder"))
        agenda.control("u", "reminders", "one", "put", task)
        agenda.clock.now += 3
        agenda.changed()
        with client.websocket_connect("/scene/events?user_id=u") as ws:
            packet = ws.receive_json()
            if not packet["items"]:
                packet = ws.receive_json()
            assert packet["items"][0]["text"] == "one"
            receipt = {"group": "notification", "key": packet["items"][0]["id"], "op": "shown"}
            assert client.post("/scene/agenda?user_id=other", json=receipt).status_code == 409
            assert client.post("/scene/agenda?user_id=u", json=receipt).is_success
            assert agenda.inbox("u") and agenda.read("u")["notifications"][-1]["status"] == "shown"
            reply = client.post(
                "/scene/agenda?user_id=u",
                json={
                    "op": "dismiss",
                    "key": packet["items"][0]["id"],
                    "group": "inbox",
                },
            )
            assert reply.is_success
    assert not agenda.inbox("u")


def test_deferred_projection_cannot_overwrite_a_newer_committed_value(agenda):
    install(
        agenda,
        plan("first", 10, kind="state", args={"n": 1}, requires=["missing"]),
        plan("second", 20, kind="state", args={"n": 2}),
    )
    agenda.clock.now += 30
    ticket = agenda.claim("u", screen())
    assert ticket["keys"] == ["second"]
    assert agenda.confirm("u", ticket, screen(), Decision(), True)
    assert not agenda.claim("u", screen(objects=["missing"]))
    assert agenda.poll("u", "one", 1)["world"] == {"n": 2}


def test_environment_change_during_delivery_rejects_stale_result(agenda):
    install(agenda, plan(when={"flag": True}))
    agenda.update_environment("u", {"flag": True})
    agenda.clock.now += 5
    ticket = agenda.claim("u", screen())
    assert ticket
    agenda.update_environment("u", {"flag": False})
    assert not agenda.prepare("u", ticket, screen(), Decision())
    assert not agenda.confirm("u", ticket, screen(), Decision(), True)


def schedule_decision(agenda, key="choice", **trigger):
    spec = Plan(key=key, kind="decision", intent="根据最近交流选择合适的行动",
                trigger=Trigger(**(trigger or {"after_seconds": 10})))
    agenda.control("u", "reminders", key, "put", spec)


@pytest.mark.parametrize("speak", [False, True])
def test_scheduled_decision_uses_current_page_without_forcing_a_notification(core_db, agenda, speak):
    outcome = {"action": "show", "args": {"count": 3}, "planning": {
        "plans": [plan("later", 1800)], "life": {"progress": 3}
    }}
    if speak:
        outcome.update(answer="在这里说话", delivery="scene")
    agent, app = mock_service(core_db, agenda, outcome)
    schedule_decision(agenda)
    with TestClient(app) as client, client.websocket_connect("/scene/events?user_id=u") as ws:
        assert ws.receive_json()["type"] == "inbox"
        pulse = {"place": "one", "revision": 1}
        ws.send_json(pulse)
        assert ws.receive_json()["delay"] <= 10
        agenda.clock.now += 10
        ws.send_json(pulse)
        assert ws.receive_json()["probe"]
        here = screen(summary="现场信息", live_reply=True)
        ws.send_json(here.model_dump())
        cmd = ws.receive_json()
        assert cmd["action"] == "show" and cmd["args"] == {"count": 3}
        assert cmd.get("answer") == outcome.get("answer")
        ws.send_json({"id": cmd["id"], "ok": True, **here.stamp()})
        assert ws.receive_json()["type"] == "settled"
    assert not agenda.inbox("u")
    assert agenda.view("u")["life"] == {"progress": 3}
    assert [p["key"] for p in agenda.view("u")["plans"]] == ["later"]
    assert not agenda.view("u")["reminders"]
    create = agent.llm.with_options.return_value.chat.completions.create
    assert create.call_count == 1
    context = json.loads(create.call_args.kwargs["messages"][-1]["content"])
    assert context["screen"] == "现场信息" and context["activities"] == here.activities
    assert context["scheduled"][0]["key"] == "choice"


def test_scheduled_background_judgment_merges_current_user_context_and_can_be_silent(core_db, agenda):
    agent, _ = mock_service(core_db, agenda, {"planning": {"life": {"progress": 1}}})
    agent.short_term.save_turn("other", [{"role": "user", "content": "另一个账号"}])
    agent.short_term.save_turn("u", [
        {"role": "user", "content": "这件事我处理完了"},
        FakeMessage(tool_call("a", "respond_to_user", {"answer": "收到"})).model_dump(),
    ])
    for i in range(7):
        agent.short_term.save_turn("u", [
            {"role": "user", "content": f"后续对话{i}"},
            FakeMessage(tool_call("b", "respond_to_user", {"answer": "好"})).model_dump(),
            {"role": "tool", "tool_call_id": "b", "content": "回执正文"},
        ])
    for key in ("first", "second"):
        schedule_decision(agenda, key, daily="13:01")
    agenda.clock.now += 60
    queue = []
    agenda.drain(submit=queue.append)
    other = Agenda(core_db, agenda.clock)
    other.drain(submit=queue.append)
    assert not other.claim("u", screen())
    (user, ticket), = queue
    asyncio.run(Service(lambda: agent).run(None, user, None, ticket=ticket))
    assert not agenda.inbox("u")
    assert agenda.view("u")["life"] == {"progress": 1}
    assert all(t["at"].startswith("2026-12-25T13:01") for t in agenda.view("u")["reminders"])
    run, = agent.short_term.debug.page("u", source="scheduled")["items"]
    assert run["llm"] == 1 and run["status"] == "ok" and run["answer"] is None
    trace = agent.short_term.debug.detail("u", run["id"])["trace"]
    assert trace[-1]["browser_ok"] is None
    prompt = next(t["messages"][-1]["content"] for t in trace if t["type"] == "llm")
    data = json.loads(prompt)
    assert "另一个账号" not in prompt and data["dialogue"][0]["user"].endswith("这件事我处理完了")
    assert len(data["dialogue"]) == 8 and all(t["at"] for t in data["dialogue"])
    assert data["dialogue"][-1]["assistant"] == "好" and "回执正文" not in prompt
    assert data["dialogue"][0]["assistant"] == "收到"
    assert data["screen"] is None and data["memories"][0]["id"] == "hit-1"
    assert set(data["due"]) == {"first", "second"}
    assert not agenda.confirm("u", ticket, None, Decision(answer="重复投递"), True)
    assert not agenda.inbox("u")


def test_background_worker_can_choose_to_send_without_an_open_browser(core_db, agenda):
    agent, app = mock_service(core_db, agenda, {"answer": "可以出发了。"})
    schedule_decision(agenda)
    agenda.clock.now += 10
    with TestClient(app):
        deadline = time.monotonic() + 4
        while not agent.short_term.debug.page("u", source="scheduled")["items"] and time.monotonic() < deadline:
            time.sleep(0.02)
    assert [item["text"] for item in agenda.inbox("u")] == ["可以出发了。"]
    assert not agenda.view("u")["reminders"]
    agent.llm.with_options.assert_called_once_with(max_retries=0)


def test_cancel_while_queued_skips_model_call(core_db, agenda):
    agent, _ = mock_service(core_db, agenda, {"answer": "旧消息"})
    schedule_decision(agenda)
    agenda.clock.now += 10
    queue = []
    agenda.drain(submit=queue.append)
    (user, ticket), = queue
    agenda.control(user, "reminders", "choice", "cancel")
    asyncio.run(Service(lambda: agent).run(None, user, None, ticket=ticket))
    agent.llm.with_options.assert_not_called()
    assert not agenda.inbox(user)


@pytest.mark.parametrize("change", ["cancel", "pause", "replace", "new_turn", "timeout"])
def test_stale_scheduled_decisions_never_commit(agenda, change):
    schedule_decision(agenda)
    agenda.clock.now += 10
    queue = []
    agenda.drain(submit=queue.append)
    (user, ticket), = queue
    if change == "replace":
        schedule_decision(agenda, after_seconds=600)
    elif change == "new_turn":
        agenda.begin_turn(user)
    elif change == "timeout":
        agenda.clock.now += 42
        agenda.drain(submit=queue.append)
        assert len(queue) == 1
    else:
        agenda.control(user, "reminders", "choice", change)
    assert not agenda.confirm(user, ticket, None, Decision(answer="旧结果"), True)
    assert not agenda.inbox(user)
    if change == "replace":
        assert agenda.read(user)["reminders"]["choice"]["due"] == agenda.clock.now + 600


def test_fixed_reminders_bypass_scheduled_decision_budget(agenda, monkeypatch):
    monkeypatch.setattr(settings, "scheduled_daily", 0)
    schedule_decision(agenda)
    agenda.control("u", "reminders", "fixed", "put", Plan.model_validate(plan("fixed", kind="reminder")))
    agenda.clock.now += 10
    queue = []
    agenda.drain(submit=queue.append)
    assert not queue and [item["text"] for item in agenda.inbox("u")] == ["fixed"]
    assert agenda.view("u")["recent"][-1]["status"] == "budget"


def test_restart_and_missed_cycles_make_one_decision_not_one_notification_per_day(agenda):
    schedule_decision(agenda, daily="13:01")
    agenda.clock.now += 86400 * 5 + 65
    restarted = Agenda(agenda.db, agenda.clock)
    jobs = []
    restarted.drain(submit=jobs.append)
    (user, ticket), = jobs
    assert restarted.confirm(user, ticket, None, Decision(), True)
    assert not restarted.inbox(user)
    assert restarted.view(user)["reminders"][0]["at"] == "2026-12-30T13:01:00+08:00"
    restarted.drain(submit=jobs.append)
    assert len(jobs) == 1


def test_scheduled_task_is_not_creatable_by_an_autonomous_plan():
    with pytest.raises(ValueError):
        parse_decision(json.dumps({"planning": {"plans": [plan(kind="decision")]}}), {}, [])


@pytest.mark.parametrize("answer", ["fixed", "independent"])
def test_fixed_delivery_precedes_decision_and_only_matching_text_is_suppressed(core_db, agenda, answer):
    agent, _ = mock_service(core_db, agenda, {"answer": answer})
    schedule_decision(agenda)
    agenda.control("u", "reminders", "fixed", "put", Plan.model_validate(plan("fixed", kind="reminder")))
    agenda.clock.now += 10
    assert not agenda.claim("u", screen())
    queue = []
    agenda.drain(submit=queue.append)
    (user, ticket), = queue
    asyncio.run(Service(lambda: agent).run(None, user, None, ticket=ticket))
    create = agent.llm.with_options.return_value.chat.completions.create
    assert create.call_count == 1
    context = json.loads(create.call_args.kwargs["messages"][-1]["content"])
    assert [v["text"] for v in context["fixed_deliveries"]] == ["fixed"]
    assert sorted(item["text"] for item in agenda.inbox("u")) == sorted({"fixed", answer})
