"""一次对话的可用工具、临时消息和可回放历史。所有状态均限于本轮。"""

import json

from my_agent.debug_log import DebugRun
from my_agent.memory.replay import dialogue, pack_recall
from my_agent.scene import (
    OPENING,
    SCENE_PROMPT,
    SceneDelivery,
    parse_scene_reply,
    scene_context,
    scene_tools,
)
from my_agent.scheduler.model import PLANNING_SCHEMA, SCENE_PLANNING
from my_agent.scheduler.store import dump
from my_agent.tools import ToolContext, ToolRegistry, ToolResult
from my_agent.tools.memory import EVIDENCE_GUIDE, RECALL_GUIDE
from my_agent.workspace.tool import SCENE_GUIDE
from my_agent.world import CONTINUE_PROMPT, RUNTIME_PROMPT, WorldInspector


class InvalidBatch(ValueError):
    """在任何工具执行前拒绝整批请求。"""


class Turn:
    finish_tools = ("respond_to_user", "workspace", "schedule")

    def __init__(self, run: DebugRun, registry: ToolRegistry, history: list[dict],
                 delivery: SceneDelivery | None, agenda: dict | None, hits: list[dict],
                 contract: dict | None = None, *, prior_user_messages: tuple[str, ...] = ()):
        self.ctx = ToolContext(user_id=run.user_id, trace=run.trace, message=run.message or "",
                               prior_user_messages=prior_user_messages)
        self.delivery = delivery
        self.inspector = None
        self.prompt = ""
        history, hits = pack_recall(history, hits)
        self.messages = [{"role": "system", "content": ""}, *dialogue(history)]
        self.schemas = registry.schemas()
        inspect = None
        if delivery:
            request, browser = delivery.request, delivery.browser
            self.prompt = SCENE_PROMPT + RUNTIME_PROMPT
            if request.message and registry.get("workspace"):
                self.prompt += SCENE_GUIDE
            if request.message and request.world:
                self.prompt += CONTINUE_PROMPT
                self.inspector = WorldInspector(browser)
                inspect = self.inspector.tool()
            planning = None
            if agenda:
                if request.message:
                    self.prompt += """
用户委托将来提醒，必须用 schedule 登记并核对回执。即使通知权限未开也先安排站内提醒，除非用户明确排除。
只有宿主负责浏览器通知。严禁在沙箱中申请权限、调用 Notification 或用页面计时器代替调度。
用户可在「… → 计划与提醒」启用本浏览器通知。default 是尚未选择，denied 是已拒绝，disabled 是未开启，
enabled 表示已启用，页面保持连接时宿主可尝试通知，unavailable 表示不可用。不要保证设备一定展示。
"""
                if agenda["enabled"]:
                    self.prompt += SCENE_PLANNING
                    planning = PLANNING_SCHEMA
                # 提醒详情由用户需要时再查询。
                context = {k: v for k, v in agenda.items() if k != "reminders"}
                context["notifications"] = request.notifications
                context["reminder_count"] = len(agenda.get("reminders", []))
                self.messages.append({"role": "user", "content": "本轮环境与计划（只读）" + dump(context)})
            self.schemas = scene_tools(self.schemas, request, inspect, planning)
            self.context_start = len(self.messages)
            self.messages.append({"role": "user", "content": scene_context(request, hits, contract, history=history)})
        self.start = len(self.messages)
        self.messages.append({"role": "user", "content": OPENING if run.message is None else run.message})
        self.history = [self.messages[-1]]
        self.tools = {}
        for schema in self.schemas:
            name = schema["function"]["name"]
            self.tools[name] = inspect if inspect and name == inspect.name else registry.get(name)
        self.final_schemas = [s for s in self.schemas if s["function"]["name"] == "respond_to_user"]
        self.reason = None
        self.finishing = False
        self.steps = []
        self.previous_batch = []
        self.failures: set[tuple[str, str, str]] = set()
        self.failure_answer: str | None = None
        self.unresolved = {}

    def model_messages(self, schemas: list[dict]) -> list[dict]:
        """只在允许查询时给出当前阶段的规则，不把选择工具的提示随结果反复重放。"""
        if not any(s["function"]["name"] == "search_memory" for s in schemas):
            return self.messages
        if not self.steps:
            guide = RECALL_GUIDE
        elif "search_memory" in self.steps[-1]:
            guide = EVIDENCE_GUIDE
        else:
            return self.messages
        # 页面协议较长，在历史之后单列规则，不拼入用户原话或页面数据。
        if self.delivery:
            i = self.context_start
            return [*self.messages[:i], {"role": "system", "content": guide}, *self.messages[i:]]
        return [{"role": "system", "content": self.messages[0]["content"] + guide}, *self.messages[1:]]

    def confirmation(self):
        parts = []
        for step in self.ctx.commits:
            if step["type"] == "workspace":
                if step["op"] == "invoke":
                    parts.append(f"写入已提交，影响 {step['count']} 行")
                elif step["op"] == "publish":
                    parts.append("应用已发布")
                else:
                    parts.append("已创建工作区")
            elif step["type"] == "schedule":
                if step.get("at"):
                    label = "提醒" if step["kind"] == "reminder" else "定时决策"
                    parts.append(f"{label}已安排在 {step['at'][:19].replace('T', ' ')}")
                else:
                    parts.append("定时操作已提交")
        return "。".join(parts)

    def _parse(self, message: dict) -> list[dict]:
        calls = message.get("tool_calls") or []
        names = [call["function"]["name"] for call in calls]
        self.steps.append(names)
        if not calls:
            raise InvalidBatch("未提交工具调用")
        if self.reason and any(n != "respond_to_user" for n in names):
            raise InvalidBatch("未按指定工具回答")
        arguments = []
        for call, name in zip(calls, names):
            if name not in self.tools:
                if not self.delivery:
                    raise RuntimeError(f"LLM 调用了未注册的工具: {name!r}，已注册: {list(self.tools)}")
                raise InvalidBatch("请求了当前场景不可用的工具")
            reply = name == "respond_to_user"
            # 写入已提交时，截断的台词可能声称其他动作也已完成，必须按真实回执恢复。
            parse = parse_scene_reply if self.delivery and reply and not self.ctx.commits else json.loads
            try:
                args = parse(call["function"]["arguments"])
            except json.JSONDecodeError as exc:
                raise InvalidBatch(
                    f"{name} 参数 JSON 无效，位置 {exc.pos + 1}，总长 {len(exc.doc)}"
                ) from exc
            except (ValueError, TypeError) as exc:
                raise InvalidBatch("工具参数不完整") from exc
            if not isinstance(args, dict) or (reply and (
                not isinstance(args.get("answer"), str) or not args["answer"].strip()
            )):
                raise InvalidBatch("工具参数不完整")
            if self.finishing and (name not in self.finish_tools or
                                   (not reply and args.get("op") in ("list", "describe"))):
                raise InvalidBatch("已结束工具查询")
            if reply:
                facts = args.get("memory_save", [])
                if not isinstance(facts, list) or not all(isinstance(f, str) for f in facts):
                    args.pop("memory_save", None)
            arguments.append(args)

        # 原始请求保留在调试轨迹。交付、回放、记忆和计划只看到最后一次回答。
        if names.count("respond_to_user") > 1:
            last = max(i for i, n in enumerate(names) if n == "respond_to_user")
            keep = [i for i, n in enumerate(names) if n != "respond_to_user" or i == last]
            message["tool_calls"] = [calls[i] for i in keep]
            arguments = [arguments[i] for i in keep]
        return arguments

    def accept(self, response, *, can_retry: bool) -> ToolResult | None:
        """整批预检后执行。临时查询和失败尝试只参与当前推理。"""
        message = response.model_dump()
        arguments = self._parse(message)
        calls = message["tool_calls"]
        names = [c["function"]["name"] for c in calls]
        batch = [(n, a) for n, a in zip(names, arguments) if n != "respond_to_user"]
        if batch and batch == self.previous_batch:
            self.reason = "重复调用"
            return None
        self.previous_batch = batch

        results = [self.tools[n].handler(a, self.ctx) for n, a in zip(names, arguments)]
        # 参数中的引文、措辞等可以变化。只比较工具报告的稳定目标和错误原因。
        failures = {
            (name, r.failure.target, r.failure.code): r.failure.answer
            for name, r in zip(names, results) if r.failure
        }
        final = all(r.final for r in results)
        repair = None
        if not final:
            for name, result in zip(names, results):
                if result.failure:
                    self.unresolved[name, result.failure.target] = result.failure.answer
                elif result.data.get("target"):
                    self.unresolved.pop((name, result.data["target"]), None)
            self.failure_answer = next(iter(self.unresolved.values()), None)
            if self.failures.intersection(failures):
                self.reason = "相同操作重复失败"
            self.failures.update(failures)
            if self.inspector and self.inspector.stop_reason:
                self.reason = self.inspector.stop_reason
            elif "respond_to_user" in names:
                self.reason = "同时查询和回答"
        elif self.delivery:
            repair = self.delivery.submit(results[-1], arguments[-1], self.ctx.trace, can_retry, self.ctx.commits)
            if repair:
                self.reason = "页面修正"

        # 组装成对的请求和回执。只有页面修正需要向模型重发原始脚本。
        replay, receipts = [], []
        self.messages.append(message)
        for name, call, result in zip(names, calls, results):
            content = repair or result.content
            if result.final and not final:
                content = "本轮还调用了其他工具，请先查看工具结果，再决定最终回答。"
            if name == "respond_to_user" and not repair:
                if final and self.ctx.commits:
                    content += " 已确认的操作：" + self.confirmation()
                    # 后续对话可找回已发布的目标，不回放写入参数、业务结果行或请求标识。
                    apps = [{k: step[k] for k in ("binding", "op", "name", "count") if k in step}
                            for step in self.ctx.commits if "binding" in step]
                    if apps:
                        content += dump(apps)
                saved = {"answer": result.data["answer"]}
                if facts := result.data.get("memory_save"):
                    saved["memory_save"] = facts
                call["function"]["arguments"] = json.dumps(saved, ensure_ascii=False)
            receipt = {"role": "tool", "tool_call_id": call["id"], "content": content}
            self.messages.append(receipt)
            if not repair and (final or self.tools[name].replay_intermediate):
                replay.append(call)
                receipts.append(receipt)
        if replay:
            self.history.extend([{**message, "tool_calls": replay}, *receipts])
        return results[-1] if final and not repair else None
