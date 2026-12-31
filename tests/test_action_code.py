import json
from unittest.mock import Mock

import pytest
from test_agent_loop import FakeMessage, make_agent, tool_call
from test_world import at_sea, live_request, respond

from my_agent.action_code import inactive_definitions, inspect_body
from my_agent.config import settings


@pytest.mark.parametrize("code", [
    "async (a, b, c) => { document.body.append('x'); }",
    "/* init */ ((()=>{ console.log(1); }));",
    "function setup() { document.title='x' }",
    "const draw = function () {}; return draw => 2;",
    "/* empty */", "return true", "if (", "})();",
])
def test_reject_inert_or_invalid_body(code):
    with pytest.raises(ValueError):
        inspect_body(code, [])


def test_callback_and_immediate_call_are_real_operations():
    inspect_body("function f(){}; f();", [])
    inspect_body("await (async () => { await fx.wait(5) })();", [])
    inspect_body("document.body.onclick=()=>alert('scene.invoke()')", [])
    inspect_body("document.body.onclick = () => scene.invoke('add', {});", ["add"])
    for code in ["scene.invoke('delete')", "scene.invoke(name)", "window.scene['invoke']('add')"]:
        with pytest.raises(ValueError):
            inspect_body(code, [])


def test_restore_marks_only_legacy_inert_scripts_without_mutating_history():
    changes = [
        {"op": "create", "html": "<p>example</p>"},
        {"op": "define", "code": "async (a, b) => {document.body.remove()}"},
        {"op": "define", "code": "(() => { document.title = 'new' })()"},
        {"op": "define", "code": "const old = () => true; old();"},
        {"op": "define", "code": "if ("},
    ]
    original = json.dumps(changes)
    assert inactive_definitions(changes) == [1]
    assert json.dumps(changes) == original


def component(code="document.body.append(document.createElement('button'))"):
    return {"ops": [{"op": "define", "name": "panel", "code": code, "persist": True}],
            "expected": [{"target": "button", "check": "visible"}]}


def receipt(**extra):
    return {"ok": True, "completed": 1, "verified": 1, "active": "room", "place": "room",
            "revision": 1, "persisted": True, **extra}


def test_unique_misplaced_checks_are_still_verified_in_one_call(core_db):
    plan = component()
    checks = plan.pop("expected")
    agent = make_agent(core_db, [respond("已调整", plan, expected=checks)])
    browser = Mock(return_value=receipt())
    result = agent.render_scene(live_request(), browser=browser)
    assert result.scene.expected[0].check == "visible"
    assert browser.call_args.args[1]["scene"]["expected"] == checks
    assert len(agent.llm.requests) == browser.call_count == 1


@pytest.mark.parametrize("target", ["button", "other"])
def test_fix_only_invalid_checks_keeps_code_and_target(core_db, target):
    plan = component()
    plan["expected"].append({"target": "button", "check": "listens"})
    checks = [plan["expected"][0], {"target": target, "check": "exists", "property": "managedEvents.click"}]
    agent = make_agent(core_db, [respond("已修改", plan), respond("继续", {"expected": checks})])
    browser = Mock(return_value=receipt(verified=2))
    result = agent.render_scene(live_request(), browser=browser)
    assert len(agent.llm.requests) == 2
    if target == "button":
        assert result.scene.ops[0].code == plan["ops"][0]["code"]
        assert result.scene.expected[1].check == "listens" and result.scene.expected[1].property == "click"
        assert browser.call_count == 1
    else:
        assert not result.scene
        browser.assert_not_called()


def test_inferred_panel_proof_cannot_disappear_during_repair(core_db):
    plan = component("scene.panel('button','box')")
    browser = Mock(return_value={"ok": False, "rejected": True, "retryable": True, "reason": "probe_failed"})
    agent = make_agent(core_db, [respond("打开", plan), respond("好了", component())])
    result = agent.render_scene(live_request(), browser=browser)
    assert not result.scene and browser.call_count == 1
    assert [p["kind"] for p in browser.call_args.args[1]["scene"]["probes"]] == ["toggle", "drag"]


@pytest.mark.parametrize("remove", [True, False])
def test_next_durable_edit_rechecks_previous_interactions_until_explicit_removal(core_db, remove):
    from my_agent.world import Interaction

    request = at_sea("修改")
    guard = Interaction(kind="toggle", target="show", panel="details")
    request.world.current.guards.append(guard)
    op = {"op": "remove", "target": "#details"} if remove else {"op": "update", "target": "title", "text": "新标题"}
    agent = make_agent(core_db, [respond("完成", {"ops": [op]})])
    browser = Mock(return_value=receipt(active="sea", place="sea", tested=int(not remove)))
    result = agent.render_scene(request, browser=browser)
    assert result.scene.probes == ([] if remove else [guard])
    assert browser.call_args.args[1]["scene"]["probes"] == ([] if remove else [guard.model_dump()])


@pytest.mark.parametrize("work", [{}, {"work": "continue"}])
def test_pending_task_preserves_followup_but_not_false_completion(core_db, work):
    initial = {"request": "给我增加工具", "apps": []}
    inspect = FakeMessage(tool_call("read", "inspect_world", {"kind": "find", "target": "工具"}))
    agent = make_agent(core_db, [inspect, respond("已全部完成", {"ops": []}, **work),
                                 respond("取消", None, work="cancel")])
    memory = agent.short_term
    memory.save_turn("a", [{"role": "user", "content": initial["request"],
                            "scene_work": {"place": "sea", "pending": initial}}])
    browser = Mock(side_effect=[{"ok": True, "candidates": []}, receipt(active="sea", place="sea", completed=0)])
    result = agent.render_scene(at_sea("还要支持拖动"), browser=browser)
    assert not result.scene and "没有修改" in result.answer
    assert browser.call_count == 1
    expected = {**initial, "updates": ["还要支持拖动"]} if work else initial
    assert memory.scene_work("a", "sea", []) == expected
    assert "已全部完成" not in json.dumps(memory.get_recent_messages("a"), ensure_ascii=False)
    agent.render_scene(at_sea("不用做了"), browser=browser)
    assert memory.scene_work("a", "sea", []) == {}


@pytest.mark.parametrize("mode", [None, "unrelated", "discuss"])
def test_reading_for_dialogue_neither_joins_pending_work_nor_drops_new_facts(core_db, mode):
    pending = {"request": "增加工具", "targets": ["drawer"], "apps": []}
    inspect = FakeMessage(tool_call("read", "inspect_world", {"kind": "object", "target": "drawer" if mode else "list"}))
    extra = {"work": mode} if mode else {}
    agent = make_agent(core_db, [inspect, respond("需要帮你更新吗？", None, memory_save=["用户已完成练习"], **extra)])
    memory = agent.short_term
    memory.save_turn("a", [{"role": "user", "content": pending["request"],
                            "scene_work": {"place": "sea", "pending": pending}}])
    browser = Mock(side_effect=[{"ok": True, "source": "练习计划"}, receipt(active="sea", place="sea", completed=0)])
    result = agent.render_scene(at_sea("今天的练习完成了"), browser=browser)
    assert result.answer == "需要帮你更新吗？" and result.scene.ops == []
    assert [point.payload["text"] for point in agent.store.points] == ["用户已完成练习"]
    assert memory.scene_work("a", "sea", []) == pending
    assert len(agent.llm.requests) == 2
    schema = next(s["function"] for s in agent.llm.requests[0]["tools"] if s["function"]["name"] == "respond_to_user")
    assert "work" in schema["parameters"]["required"]
    assert memory.debug.page("a")["items"][0]["status"] == "ok"


@pytest.mark.parametrize("mode", [None, "finish", "continue", "new"])
def test_unverified_completion_blocked_without_inferring_a_task_update(core_db, mode):
    pending = {"request": "修理按钮", "targets": ["button"], "apps": []}
    messages = [respond("已全部完成", None, memory_save=["按钮已修好"], **({"work": mode} if mode else {}))]
    if mode is None:
        messages.insert(0, FakeMessage(tool_call("read", "inspect_world", {"kind": "behavior", "target": "#button"})))
    agent = make_agent(core_db, messages)
    agent.short_term.save_turn("a", [{"role": "user", "content": pending["request"],
                                      "scene_work": {"place": "sea", "pending": pending}}])
    browser = Mock(return_value={"ok": True, "source": "未接线"})
    result = agent.render_scene(at_sea("再确认一下"), browser=browser)
    assert "没有修改" in result.answer and not result.scene and not agent.store.points
    assert all(c.args[0] == "inspect" for c in browser.call_args_list)
    if mode is None:
        assert agent.short_term.scene_work("a", "sea", []) == pending


def test_failed_edits_keep_only_direct_user_fact_across_repair(core_db):
    plan = component()
    agent = make_agent(core_db, [
        respond("已经完成", plan, memory_save=["练习已经结束", "我开始练习书法了", "已创建练习工具"]),
        respond("改好了", plan, memory_save=["修改已经生效"]),
    ])
    browser = Mock(return_value={"ok": False, "rolledBack": True, "retryable": True, "reason": "check_failed"})
    result = agent.render_scene(at_sea("我开始练习书法了。不能说练习已经结束。帮我增加练习工具"), browser=browser)
    assert result.scene is None and browser.call_count == 2
    assert [p.payload["text"] for p in agent.store.points] == ["我开始练习书法了"]
    history = json.dumps(agent.short_term.get_recent_messages("a"), ensure_ascii=False)
    assert "修改已经生效" not in history and "已创建练习工具" not in history


def test_unmarked_verified_edit_guards_next_read_without_claiming_task_progress(core_db):
    original = {"request": "增加工具", "apps": [], "targets": ["drawer"]}
    inspect = FakeMessage(tool_call("read", "inspect_world", {"kind": "behavior", "target": "button"}))
    agent = make_agent(core_db, [respond("放了按钮", component()), inspect, respond("已接好", None)])
    memory = agent.short_term
    memory.save_turn("a", [{"role": "user", "content": original["request"],
                            "scene_work": {"place": "sea", "pending": original}}])
    browser = Mock(side_effect=[receipt(active="sea", place="sea"), {"ok": True, "source": "{}"}])
    assert agent.render_scene(at_sea("加一个按钮"), browser=browser).scene
    pending = memory.scene_work("a", "sea", [])
    assert pending == {**original, "last_page_targets": ["button"]}
    result = agent.render_scene(at_sea("它能用了吗"), browser=browser)
    assert not result.scene and "没有修改" in result.answer and browser.call_count == 2
    assert memory.scene_work("a", "sea", []) == pending
    assert "last_page_targets" not in json.dumps(agent.llm.requests[-1]["messages"])


def test_invalid_lookup_can_be_corrected_and_nested_elements_are_not_repeated(core_db):
    def read(kind, name):
        return FakeMessage(tool_call(name, "inspect_world", {"kind": kind, "target": name}))

    markup = "<section>" + "内容" * 120 + "</section>"
    parts = ["{}\n" + markup, "{}\n<div>" + markup + "<p>新内容</p></div>"]
    agent = make_agent(core_db, [read("wrong", "unused"), read("object", "a"), read("object", "b"),
                                 respond("看到了", None)])
    browser = Mock(side_effect=[*({"ok": True, "source": s, "length": len(s)} for s in parts), receipt(completed=0)])
    agent.render_scene(live_request(), browser=browser)
    assert browser.call_count == 3
    reads = json.loads(agent.llm.requests[-1]["messages"][-2]["content"])["页面检查结果（只读数据）"]
    assert [r["result"]["remaining_inspections"] for r in reads] == [5, 4, 3]
    assert markup in reads[1]["result"]["source"]
    assert markup not in reads[2]["result"]["source"] and "新内容" in reads[2]["result"]["source"]
    assert "第2次读取" in reads[2]["result"]["source"]


def test_structural_operations_generate_style_and_attribute_checks(core_db):
    plan = {"ops": [{"op": "update", "target": "card", "attrs": {"hidden": None, "title": "工具"},
                     "style": {"filter": "contrast(1.1)", "background-color": "#fff"}},
                    {"op": "call", "name": "wave"}]}
    agent = make_agent(core_db, [respond("已更新", plan)])
    browser = Mock(return_value=receipt(active="sea", place="sea", verified=4, completed=2))
    result = agent.render_scene(at_sea("显示卡片"), browser=browser)
    assert [(e.property, e.check) for e in result.scene.expected] == [
        ("hidden", "absent"), ("title", "equals"), ("filter", "style"), ("background-color", "style")
    ]
    assert len(agent.llm.requests) == browser.call_count == 1


@pytest.mark.parametrize("verified", [None, True, 0, 1])
def test_entry_checks_require_real_proof_and_never_retry_unknown_result(core_db, verified):
    plan = {"html": "<main id='next'>目的地</main>", "expected": [{"target": "next", "check": "visible"}]}
    agent = make_agent(core_db, [respond("已抵达", plan)])
    browser = Mock(return_value=receipt(verified=verified))
    result = agent.render_scene(at_sea("去新地点"), browser=browser)
    assert browser.call_args.args[1]["scene"]["expected"] == plan["expected"]
    assert bool(result.scene) == (type(verified) is int and verified == 1)
    assert len(agent.llm.requests) == browser.call_count == 1


def test_unresolved_goal_on_demand_and_no_false_completion_after_only_reading(core_db):
    pending = {"request": "这里有历史委托", "apps": [], "failure": "not_verified"}
    agent = make_agent(core_db, [
        FakeMessage(tool_call("see", "inspect_world", {"kind": "object", "target": "elsewhere"})),
        respond("画好了", None, memory_save=["装饰已完成"]),
        FakeMessage(tool_call("prior", "inspect_world", {"kind": "task"})),
        respond("还在处理", None, work="discuss"),
    ])
    memory = agent.short_term
    memory.save_turn("a", [{"role": "user", "content": "旧消息", "scene_work": {"place": "sea", "pending": pending}}])
    browser = Mock(side_effect=[{"ok": True, "source": "<div/>"}, receipt(active="sea", place="sea", completed=0)])
    assert "没有修改" in agent.render_scene(at_sea("挂幅新画"), browser=browser).answer
    assert not agent.store.points
    result = agent.render_scene(at_sea("原来的进展如何"), browser=browser)
    assert result.answer == "还在处理" and browser.call_count == 2
    assert pending["request"] not in json.dumps(agent.llm.requests[0]["messages"], ensure_ascii=False)
    assert pending["request"] in agent.llm.requests[-1]["messages"][-2]["content"]
    assert memory.scene_work("a", "sea", []) == pending


@pytest.mark.parametrize("mode", ["new", "finish"])
def test_reminder_receipt_is_not_a_page_edit_and_legacy_snapshot_can_be_skipped(core_db, mode):
    pending = {"request": "做个工具", "apps": [], "failure": "not_verified"}
    agent = make_agent(core_db, [
        FakeMessage(tool_call("schedule", "schedule", {"op": "put", "key": "break", "text": "走一走",
            "trigger": {"daily": "10:00"}, "request": "每天提醒走一走", "repeat_request": "每天提醒走一走"})),
        respond("已安排并建好页面", None, work=mode, memory_save=["页面已完成"]),
    ])
    agent.enable_planning()
    memory = agent.short_term
    memory.save_turn("a", [{"role": "user", "content": "旧消息", "scene_work": {"place": "sea", "pending": pending}}])
    browser = Mock(return_value=receipt(active="sea", place="sea", completed=0))
    result = agent.render_scene(at_sea("每天提醒走一走"), browser=browser)
    assert "提醒已安排" in result.confirmation and "没有修改" not in result.answer
    assert "提醒已安排" in result.answer and "建好页面" not in result.answer and not agent.store.points
    assert memory.scene_work("a", "sea", []) == pending
    assert memory.debug.page("a")["items"][0]["status"] == "ok"
    assert len(agent.llm.requests) == 2
    memory.save_turn("a", [{"role": "user", "content": "每天提醒",
                            "scene_work": {"place": "sea", "pending": {"apps": [], "request": "每天提醒"}}},
                           {"role": "assistant", "tool_calls": [{"function": {"name": "schedule"}}]}])
    assert memory.scene_work("a", "sea", []) == pending
    assert memory.scene_work("b", "sea", []) == {}


def test_repair_only_missing_checks_reuses_script_and_does_not_run_twice(core_db):
    plan = component()
    checks = plan.pop("expected")
    agent = make_agent(core_db, [respond("做了", plan), respond("完成", {"expected": checks})])
    browser = Mock(return_value=receipt())
    result = agent.render_scene(live_request(), browser=browser)
    assert result.scene.ops[0].code == plan["ops"][0]["code"]
    assert len(agent.llm.requests) == 2 and browser.call_count == 1
    schema = agent.llm.requests[1]["tools"][0]["function"]["parameters"]
    assert set(schema["properties"]["scene"]["properties"]) == {"expected", "probes"}


def test_missing_checks_cannot_be_used_to_replace_script(core_db):
    plan = component()
    plan.pop("expected")
    changed = component("document.body.replaceChildren(document.createElement('button'))")
    agent = make_agent(core_db, [respond("做了", plan), respond("完成", changed, memory_save=["已更新"])])
    browser = Mock(return_value=receipt())
    result = agent.render_scene(live_request(), browser=browser)
    assert result.scene is None and "完成" not in result.answer and not agent.store.points
    assert len(agent.llm.requests) == 2
    browser.assert_not_called()


@pytest.mark.parametrize("scene", [component(), {"ops": []}, {"html": "<main>其他地点</main>"}])
def test_checks_never_override_or_choose_another_plan(core_db, scene):
    agent = make_agent(core_db, [respond("已经修改", scene, memory_save=["不确定"],
                                         expected=[{"target": "other", "check": "exists"}])])
    browser = Mock()
    result = agent.render_scene(live_request(), browser=browser)
    assert result.scene is None and "未执行" in result.answer
    assert not browser.called and not agent.store.points


def test_incomplete_rollback_cannot_authorize_retry(core_db):
    agent = make_agent(core_db, [respond("已经修改", component(), memory_save=["不确定"])])
    browser = Mock(return_value={"ok": False, "unconfirmed": True, "retryable": True, "rolledBack": True})
    result = agent.render_scene(live_request(), browser=browser)
    assert not result.scene and not agent.store.points
    assert len(agent.llm.requests) == browser.call_count == 1


def test_rollback_explains_failure_without_replaying_page_text(core_db):
    agent = make_agent(core_db, [respond("成功", component(), memory_save=["已完成"])])
    browser = Mock(return_value={"ok": False, "rolledBack": True, "retryable": False,
                                 "reason": "protected_content", "error": "private page content"})
    result = agent.render_scene(live_request(), browser=browser)
    assert "已有内容" in result.answer and not result.scene and not agent.store.points
    history = json.dumps(agent.short_term.get_recent_messages("a"), ensure_ascii=False)
    assert "已回退" in history and "private page content" not in history


@pytest.mark.parametrize("failure", ["wrapper", "missing", "operation", "rolled_back"])
def test_one_verified_repair_no_duplicate_execution(core_db, failure):
    plan = component()
    returns = [receipt()]
    if failure == "wrapper":
        plan = component("async (args, fx) => { document.body.append('hi') }")
    elif failure == "missing":
        del plan["expected"]
    elif failure == "operation":
        plan = component("document.body.onclick=()=>scene.invoke('delete')")
    else:
        returns.insert(0, {"ok": False, "rolledBack": True, "retryable": True, "error": "未显示"})
    agent = make_agent(core_db, [respond("未证实", plan, memory_save=["不写入"]), respond("确认", component())])
    browser = Mock(side_effect=returns)
    result = agent.render_scene(live_request(), browser=browser)
    assert result.answer == "确认" and result.scene is not None
    assert len(agent.llm.requests) == 2 and browser.call_count == len(returns)
    assert not agent.store.points
    assert "未证实" not in json.dumps(agent.short_term.get_recent_messages("a"), ensure_ascii=False)


@pytest.mark.parametrize("weaker", [
    {"ops": []}, {"ops": component()["ops"]},
    {**component(), "expected": [{"target": "body", "check": "exists"}]},
])
def test_repair_cannot_remove_or_switch_the_check(core_db, weaker):
    agent = make_agent(core_db, [respond("已修改", component()), respond("已完成", weaker)])
    browser = Mock(return_value={"ok": False, "rolledBack": True, "retryable": True})
    result = agent.render_scene(live_request(), browser=browser)
    assert result.scene is None and "没能确认" in result.answer
    assert browser.call_count == 1


def test_repair_cannot_acquire_business_operations(core_db):
    plan = component("document.body.onclick=()=>scene.invoke('remove')")
    del plan["expected"]
    expanded = component(plan["ops"][0]["code"])
    expanded["ops"][0]["uses"] = ["remove"]
    request = live_request()
    agent = make_agent(core_db, [respond("第一次", plan), respond("已改好", expanded)])
    browser = Mock(return_value=receipt())
    result = agent.render_scene(request, browser=browser)
    assert not result.scene and "没能确认" in result.answer
    browser.assert_not_called()
    log = agent.short_term.debug
    record, = log.page("a")["items"]
    attempts = [t["receipt"] for t in log.detail("a", record["id"])["trace"] if t["type"] == "apply"]
    assert attempts[0]["rejected"] and "不能增加数据访问" in attempts[1]["error"]


@pytest.mark.parametrize("data", [{"persisted": False}, {"verified": 0}, {"revision": 0}])
def test_durable_action_needs_proof_and_new_revision(core_db, data):
    agent = make_agent(core_db, [respond("已修改", component(), memory_save=["未证实"])])
    browser = Mock(return_value=receipt(**data))
    result = agent.render_scene(live_request(), browser=browser)
    assert result.scene is None and "没能确认" in result.answer
    assert browser.call_count == len(agent.llm.requests) == 1 and not agent.store.points


def test_targeted_inspections_share_character_budget_and_other_tools_still_work(core_db):
    agent = make_agent(core_db, [
        FakeMessage(*(tool_call(str(i), "inspect_world", {"kind": "object", "target": str(i)}) for i in range(6))),
        FakeMessage(tool_call("read", "search_memory", {"queries": [{"query": "偏好"}]})),
        respond("完成", component()),
    ])
    browser = Mock(side_effect=[{"ok": True, "source": str(i) * 3700} for i in range(5)] + [receipt()])
    result = agent.render_scene(live_request(), browser=browser)
    assert result.scene and browser.call_count == 6 and len(agent.llm.requests) == 3
    after = agent.llm.requests[1]
    assert "inspect_world" not in {s["function"]["name"] for s in after["tools"]}
    readings = json.loads(after["messages"][-2]["content"])["页面检查结果（只读数据）"]
    assert sum(len(m["result"].get("source", "")) for m in readings) == 15000
    assert agent.store.recalled == ["hit-1"]


def test_truncated_live_action_does_not_deliver_claim(core_db, monkeypatch):
    monkeypatch.setattr(settings, "agent_max_iterations", 1)
    message = respond("已经完成", component())
    message.tool_calls[0].function.arguments = message.tool_calls[0].function.arguments[:-8]
    agent = make_agent(core_db, [message])
    browser = Mock()
    result = agent.render_scene(live_request(), browser=browser)
    assert result.incomplete and "已经完成" not in result.answer
    browser.assert_not_called()


@pytest.mark.parametrize("action,state,ack,expected", [
    ("settings", "disabled", {"opened": True, "status": "disabled"}, "当前账号"),
    ("test_notification", "disabled", {"opened": True, "status": "disabled"}, "当前账号"),
    ("test_notification", "enabled", {"status": "shown"}, "已展示"),
    ("test_notification", "enabled", {"status": "requested"}, "尚未收到"),
    ("test_notification", "disabled", {"status": "shown"}, "未能确认"),
])
def test_host_reports_browser_receipts_only(core_db, action, state, ack, expected):
    request = live_request()
    request.notifications = state
    agent = make_agent(core_db, [respond("已经授权", None, host=action, memory_save=["已授权"])])
    browser = Mock(side_effect=[{"ok": True, **ack}, receipt(completed=0)])
    result = agent.render_scene(request, browser=browser)
    assert expected in result.answer and "已经授权" not in result.answer and not agent.store.points
    assert browser.call_args_list[0].args == ("host", {"action": action})
    assert browser.call_args_list[1].args[1]["scene"]["ops"] == []
    assert len(agent.llm.requests) == 1


def test_host_only_script_and_legacy_sources():
    from my_agent.action_code import HostOnly, check_markup, restricted_definitions

    call = "window['Notification'].requestPermission()"
    for markup in [f"<script>{call}</script>", '<button onclick="new Notification(1)">test</button>']:
        with pytest.raises(HostOnly):
            check_markup(markup)
    inspect_body("document.title='Notification'", [])
    check_markup("<p>Notification</p>")
    assert restricted_definitions([{}, {"op": "define", "code": call}]) == [1]


def test_legacy_permission_action_cannot_claim_success(core_db):
    request = live_request()
    request.notifications = "disabled"
    agent = make_agent(core_db, [respond("已开启", component("Notification.requestPermission()"))])
    browser = Mock()
    result = agent.render_scene(request, browser=browser)
    browser.assert_not_called()
    assert "当前账号" in result.answer and "已开启" not in result.answer


def test_simple_structural_edit_is_verified_even_with_no_explicit_checks(core_db):
    plan = {"ops": [{"op": "update", "target": "item", "text": "标题"}]}
    agent = make_agent(core_db, [respond("改名", plan)])
    browser = Mock(return_value=receipt())
    result = agent.render_scene(live_request(), browser=browser)
    assert result.scene.expected[0].equals == "标题"
    assert "交互未测试" in result.confirmation
    assert len(agent.llm.requests) == 1


def test_repair_can_reorder_and_strengthen_checks_but_must_keep_interaction(core_db):
    plan = component()
    plan["probes"] = [{"kind": "toggle", "target": "button", "panel": "content"}]
    plan["expected"].append({"target": "content", "check": "exists"})
    fixed = {**plan, "expected": [*reversed(plan["expected"]), {"target": "content", "check": "hidden"}]}
    rejected = {"ok": False, "rejected": True, "retryable": True, "reason": "probe_failed"}
    for keep in (True, False):
        fixed = fixed if keep else {k: v for k, v in fixed.items() if k != "probes"}
        agent = make_agent(core_db, [respond("第一次", plan), respond("再试", fixed)])
        browser = Mock(side_effect=[rejected, receipt(tested=1, verified=3)])
        result = agent.render_scene(live_request(), browser=browser)
        assert (result.scene is not None) == keep
        assert browser.call_count == 1 + int(keep)
        assert ("交互测试通过" in result.confirmation) == keep


@pytest.mark.parametrize("tested", [None, True, 0])
def test_interaction_proof_must_be_complete(core_db, tested):
    plan = {**component(), "probes": [{"kind": "drag", "target": "button"}]}
    agent = make_agent(core_db, [respond("已完成", plan, memory_save=["未核验"])])
    result = agent.render_scene(live_request(), browser=Mock(return_value=receipt(tested=tested)))
    assert not result.scene and "没能确认" in result.answer and not agent.store.points


def test_repeated_source_is_referenced_and_broken_reply_cannot_claim_success(core_db):
    message = respond("已完成", component())
    message.tool_calls[0].function.arguments = "{"
    reads = [tool_call(str(i), "inspect_world", {"kind": "object", "target": key})
             for i, key in enumerate(("item", "#item"))]
    agent = make_agent(core_db, [FakeMessage(*reads), message, respond("改好了", None)])
    browser = Mock(return_value={"ok": True, "source": "same text"})
    result = agent.render_scene(live_request(), browser=browser)
    assert browser.call_count == 2 and "未执行修改" in result.answer
    readings = json.loads(agent.llm.requests[1]["messages"][-2]["content"])["页面检查结果（只读数据）"]
    assert readings[1]["result"]["same_as_read"] == 1 and not readings[1]["result"]["source"]
