"""一次沉浸交互内的浏览器工具和操作协议。"""

import json
import re
from collections.abc import Callable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from my_agent.tools.base import Tool, ToolContext, ToolResult
from my_agent.workspace.models import Binding, Name


class Interaction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["toggle", "drag"]
    target: str = Field(min_length=1, max_length=160)
    panel: str | None = Field(default=None, min_length=1, max_length=160)

    @model_validator(mode="after")
    def validate_panel(self):
        if self.kind == "toggle" and not self.panel:
            raise ValueError("开合测试须指定 panel")
        return self


class Place(BaseModel):
    guards: list[Interaction] = Field(default_factory=list, max_length=12, exclude_if=lambda v: not v)
    binding: Binding | None = Field(default=None, exclude_if=lambda value: value is None)
    id: str = Field(min_length=1, max_length=48)
    title: str = Field(max_length=64)
    objects: str = Field(default="", max_length=360)
    appearance: str = Field(default="", max_length=180)


class WorldSnapshot(BaseModel):
    version: str = Field(min_length=1, max_length=80)
    revision: int = Field(ge=0, le=2**53 - 1)
    summary: str = Field(max_length=6000)
    current: Place | None = None
    components: list[Binding] = Field(default_factory=list, max_length=16, exclude_if=lambda v: not v)
    unbound_operations: list[Name] = Field(default_factory=list, max_length=6)
    history: list[Place] = Field(default_factory=list, max_length=5)


class ReturnTo(BaseModel):
    return_to: str = Field(min_length=1, max_length=48)


class Operation(BaseModel):
    op: Literal["call", "animate", "define", "create", "update", "replace", "remove"]
    name: str | None = None
    target: str | None = None
    args: dict | None = None
    after_ms: int | None = Field(default=None, ge=0, le=4000)
    keyframes: list[dict] | None = None
    duration: int | None = Field(default=None, ge=0, le=8000)
    code: str | None = Field(default=None, max_length=16000,
                             description="define 只写可执行函数体，不要外层函数或箭头函数。")
    uses: list[Name] | None = Field(default=None, max_length=48,
                                    description="本动作确需使用的当前应用操作名，必须与 scene.invoke 一致。")
    binding: Binding | None = Field(default=None, description="独立应用组件在 define 内指定绑定，原页面绑定不变。")
    preview_reads: list[Name] | None = Field(default=None, max_length=48)
    scope: str | None = Field(default=None, min_length=1, max_length=80,
                              description="同一组长效行为的稳定名称。define 初始化成功后替换该组旧监听与资源。")
    description: str | None = None
    retain: bool | None = None
    run: bool | None = None
    persist: bool | None = Field(
        default=None,
        description="刷新后保留。结构和样式修改默认保留。用 define 或 call 初始化持久组件时显式设为 true。",
    )
    html: str | None = None
    text: str | None = None
    style: dict[str, str | int | float] | None = None
    attrs: dict[str, str | int | float | None] | None = None


class Expectation(BaseModel):
    """只读断言，不接受表达式、属性链或可执行代码。"""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    target: str = Field(min_length=1, max_length=160)
    check: Literal["exists", "visible", "hidden", "removed", "changed", "equals", "listens",
                   "style", "absent"] = "equals"
    property: str | None = Field(default=None, min_length=1, max_length=64)
    equals: bool | int | float | str | None = None

    @model_validator(mode="after")
    def valid_check(self):
        if not self.target.strip():
            raise ValueError("缺少验证目标")
        # 检查摘要中的单个托管事件时仍按监听表核验，不能用同名 DOM 属性冒充。
        if self.check == "exists" and self.property:
            event = re.fullmatch(r"managedEvents\.([A-Za-z][\w:-]*)", self.property)
            if event:
                self.check, self.property = "listens", event[1]
        if self.check in ("equals", "changed", "listens", "style", "absent"):
            if not self.property or not self.property.strip():
                raise ValueError("需要单个可读属性")
        elif self.check != "exists" and self.property is not None:
            raise ValueError("此项检查不使用属性")
        if (self.check in ("equals", "style")) != (self.equals is not None):
            raise ValueError("仅 equals 和 style 检查需要提供比较值")
        if isinstance(self.equals, str) and len(self.equals) > 512:
            raise ValueError("比较值过长")
        return self


class ActionPlan(BaseModel):
    binding: Binding | None = Field(default=None, exclude_if=lambda value: value is None)
    ops: list[Operation] = Field(max_length=20)
    expected: list[Expectation] | None = Field(default=None, min_length=1, max_length=6)
    probes: list[Interaction] | None = Field(default=None, min_length=1, max_length=12)

    @property
    def components(self) -> list[dict]:
        return [{"index": i, "binding": op.binding.model_dump(mode="json")} for i, op in enumerate(self.ops)
                if op.binding]

    def structural_checks(self) -> list[Expectation]:
        """仅推导无歧义、能读回结果的简单修改，脚本、业务结果和交互须另行声明。"""
        checks = []
        for op in self.ops:
            if op.persist is False or op.op == "animate" or (op.op in ("call", "define") and not op.persist):
                continue
            if op.op == "remove" and op.target:
                checks.append(Expectation(target=op.target, check="removed"))
            elif op.op in ("create", "replace") and op.name:
                checks.append(Expectation(target=op.name, check="exists"))
            elif op.op == "update" and op.target:
                if op.text is not None:
                    checks.append(Expectation(target=op.target, property="textContent", equals=op.text))
                for key, val in (op.attrs or {}).items():
                    if val is None:
                        checks.append(Expectation(target=op.target, property=key, check="absent"))
                    else:
                        checks.append(Expectation(target=op.target, property=key,
                                                  equals=True if key == "hidden" else str(val)))
                for key, val in (op.style or {}).items():
                    if key == "display" and val == "none":
                        checks.append(Expectation(target=op.target, check="hidden"))
                    else:
                        checks.append(Expectation(target=op.target, check="style", property=key, equals=val))
                if op.text is None and not op.style and not op.attrs:
                    return []
            else:
                return []
        return checks if len(checks) <= 6 else []

    @property
    def durable(self) -> bool:
        return any(op.persist is not False and (
            op.op in ("create", "replace", "update", "remove")
            or op.persist and (op.op == "call" or op.op == "define" and op.run is not False)
        ) for op in self.ops)

    @property
    def uses(self) -> set[str]:
        return {name for op in self.ops if op.op == "define" for name in op.uses or []}


# 只给当前连接的 Agent 调用，不在全局工具表上挂载浏览器对象。
Browser = Callable[[str, dict], dict]


MAX_INSPECTIONS = 6
MAX_INSPECTION_CHARS = 15000
INSPECTIONS = ("object", "behavior", "initializer", "action", "drawing", "world", "find", "text")


class WorldInspector:
    """单次对话的页面读取预算，包含同一批中并列的请求。"""

    def __init__(self, browser: Browser, pending: dict | None = None):
        self.browser = browser
        self.task = {key: value for key, value in (pending or {}).items() if key != "last_page_targets"}
        self.kinds = (*INSPECTIONS, "task") if self.task else INSPECTIONS
        self._seen: set[tuple[str, str | None, int]] = set()
        self._targets: dict[tuple[str, str | None], int] = {}
        self.reads: list[dict] = []
        self.stop_reason: str | None = None
        self._remaining_chars = MAX_INSPECTION_CHARS
        self._sources = {}
        self._fragments = {}
        self._invalid = 0
        self._world_reads = 0

    def inspect(self, args: dict, ctx: ToolContext) -> ToolResult:
        result = self._read(args)
        step = {"type": "inspect", "result": result.content}
        if args.get("kind") in self.kinds:
            step["kind"] = args["kind"]
        if args.get("kind") in ("object", "behavior", "find") and isinstance(args.get("target"), str):
            step["target"] = args["target"][:160]
        ctx.trace.append(step)
        return result

    def _read(self, args: dict) -> ToolResult:
        kind = args.get("kind")
        target = None if kind in ("world", "task") else args.get("target") or None
        offset = args.get("offset", 0)
        if (
            kind not in self.kinds
            or (kind == "task" and offset != 0)
            or (target is not None and not isinstance(target, str))
            or (kind == "text" and (not target or not target.strip() or len(target) > 120))
            or type(offset) is not int
            or offset < 0
        ):
            self._invalid += 1
            remaining = MAX_INSPECTIONS - len(self._seen) - self._invalid
            if remaining <= 0:
                self.stop_reason = "页面查询上限"
            return ToolResult(content=json.dumps({
                "remaining_inspections": 0 if self.stop_reason else remaining,
                "error": "无效的页面查询。kind 可用 " + "、".join(self.kinds) + "。应用定义用 workspace.describe。",
            }, ensure_ascii=False))
        key = (kind, target, offset)
        if not self.stop_reason and key in self._seen:
            self.stop_reason = "重复页面查询"
        if self.stop_reason:
            return ToolResult(content=json.dumps({"remaining_inspections": 0, "error": self.stop_reason},
                                                 ensure_ascii=False))

        self._seen.add(key)
        ordinal = len(self._seen) + self._invalid
        if kind == "task":
            result = {"ok": True, "task": self.task}
        else:
            result = {k: v for k, v in self.browser("inspect", args).items() if k not in ("id", "version")}
        # 每条消息内临时编号，区分翻页和读取不同对象，避免记录选择器或页面内容。
        target_id = self._targets.setdefault((kind, target), len(self._targets) + 1)
        length = result.get("length")
        length = length if type(length) is int else None
        self.reads.append(
            {
                "kind": kind,
                "target_id": target_id,
                "offset": offset,
                "length": length,
                "ok": result.get("ok") is True,
            }
        )
        source = result.get("source")
        if isinstance(source, str):
            if source and source in self._sources:
                result = {**result, "source": "", "same_as_read": self._sources[source]}
            else:
                self._sources[source] = ordinal
                result = {**result, "source": source[:self._remaining_chars]}
                if kind == "object" and not offset and length == len(result["source"]):
                    # 先读子元素再读父容器时，保留容器结构并引用前次已完整发送的 DOM。
                    _, _, markup = source.partition("\n")
                    for fragment, index in self._fragments.items():
                        if fragment in markup and fragment != markup:
                            result["source"] = result["source"].replace(fragment, f"<!-- 同第{index}次读取的元素 -->")
                    if len(markup) >= 160 and markup.startswith("<"):
                        self._fragments[markup] = ordinal
            self._remaining_chars -= len(result["source"])
        self._world_reads += kind == "world"
        remaining = MAX_INSPECTIONS - ordinal
        if self._world_reads >= 3 or not self._remaining_chars:
            remaining = 0
        if not remaining:
            self.stop_reason = "页面查询上限"
        return ToolResult(
            content=json.dumps(
                {**result, "remaining_inspections": remaining, "remaining_chars": self._remaining_chars},
                ensure_ascii=False, separators=(",", ":")
            )
        )

    def tool(self) -> Tool:
        return Tool(
            name="inspect_world",
            description=(
                f"查看一处细节，最多 {MAX_INSPECTIONS} 次或 {MAX_INSPECTION_CHARS} 字符，读整页三次即停止。"
                "查询内容先用 text 按原文片段查页面文字，包括收起面板，避免逐个查容器。"
                "用 find 按控件文字或可访问名称查候选，object 定位元素。交互故障先用 behavior 查看当前元素监听和冲突，"
                "再用 initializer 按返回的编号查看初始化源码，可按 offset 续读。不要逐页遍历整个世界。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": list(self.kinds),
                    },
                    "target": {
                        "type": "string",
                        "description": "text 传待查文字（1 到 120 字），其他传对象、图层或动作名，world 或当前 drawing 时可省略",
                    },
                    "offset": {"type": "integer", "minimum": 0},
                },
                "required": ["kind"],
            },
            handler=self.inspect,
            replay_intermediate=False,
        )


def live_scene_schema() -> dict:
    # 内嵌在工具参数中，避免生成指向错误根节点的 $ref。
    operation = Operation.model_json_schema()
    operation.pop("$defs", None)
    operation["properties"].pop("preview_reads")
    operation["properties"].pop("uses")  # 从代码的字面量调用推导，不要求模型再列一次
    operation["properties"]["binding"] = {
        **Binding.model_json_schema(), "description": "独立组件的应用绑定，仅用于持久 define。",
    }
    return {
        "type": "object",
        "description": "只选一种操作。原地修改用 ops，新地点用 html，返回只填 return_to。聊天省略 scene。",
        "properties": {
            "expected": {
                "type": "array", "minItems": 1, "maxItems": 6,
                "items": Expectation.model_json_schema(),
                "description": "持久脚本检查关键结果。简单结构和样式、标准面板可省略。新页可检查初始状态。返回时省略。",
            },
            "ops": {
                "type": "array",
                "items": operation,
                "maxItems": 20,
                "description": "仅原地修改。需要显式核验时先写同级 expected。",
            },
            "html": {"type": "string", "description": "完整新地点。可选 expected，不带 ops、probes 或 return_to。"},
            "probes": {"type": "array", "items": Interaction.model_json_schema(), "minItems": 1, "maxItems": 3,
                       "description": "持久交互在独立副本测试开合、拖动。target 是控件，panel 是开合面板。"},
            "return_to": {"type": "string", "description": "可返回场景中目标地点的 id"},
        },
    }


RUNTIME_PROMPT = """
===== 当前世界的能力 =====
你在这里持续生活和对话。具体形象由你决定，记住眼下在做什么、彼此的默契。用动作和语气回应，
不要把日常对话做成菜单、功能介绍或问卷。用户说话时自然回应，避免虚构已经发生的外部事件。
开场可以让对方撞见你正在做的一件小事。动作有缘由，闲下来也可以继续手里的事。
你自己决定什么时候说话、停顿、动一下，或留在原处陪伴。不必每句都追问或提供选项。
answer 作为本轮最终说的话，与画面一起出现。不要在世界里索取身份、口令、权限。
新页面用 <title> 标出具体地点，为始终应当可见的环境物件添加有意义的 id 和 data-landmark。
在 body 的 data-appearance 属性简短记录角色外形、发型、衣着和主色。切换地点时延续当前地点
的 appearance 描述，除非用户要求改变。每轮台词使用 data-answer 或 reply 事件更新，不把开场白写死。
把角色的动作实际画出来。不要用括号、旁白或舞台说明代替表演。只说画面支持的动作和位置。
想在同一标签页刷新后保留的文本框或纯文本输出，标 data-persist="稳定的唯一名称"，勿用于敏感内容。

给可独立操作的角色、部位、环境和道具起稳定的 id 或 data-object 名。
不要随机更换助手外观。SVG 主体使用 viewBox 和 meet 完整显示，文字优先单独 HTML 换行。
主角、飞入物、道具的整体外层都要标 data-actor，让浏览器校正边界。仅背景和有意出画的装饰用
data-bleed。不要把独立动作塞进小号 SVG 或 overflow:hidden 的容器，优先在 body 下单独定位。
scene.bounds 是当前安全矩形 {left,top,right,bottom,width,height}，底部已扣除输入框。
用 scene.place(元素或名称,x,y) 放置绝对或固定定位的主体，x,y 为 0 到 1 的比例，自动留出主体尺寸。
scene.fit(元素) 可纠正越界。整段轨迹给活动部位、转身、阴影和台词留空间。缩放时可监听 resize 重排。
用 <p data-answer></p> 在合适的位置自然呈现每轮说的话，留出短句换行和长文滚动空间。
也可自行用 scene.on('reply', text=>{...}) 呈现。注意文字对比度。HTML 在独立沙箱里，
内置 window.scene，别把 scene 用作变量名。根据作品需要设计可复用能力：
- scene.registerObject(name, 对象或元素, 简介)，scene.getObject(name) 也支持 id、选择器。
  可暴露 Canvas/3D 内部状态和函数。scene.addLayer(name,(ctx,time)=>{...}) 在透明画布绘制，time 毫秒。
  最多共用两层，坐标为 CSS 像素，不要自行再乘像素比。画面尽量在 200 个节点以内，少用常驻循环。
- 根据本轮需求自行实现组件和动作。可复用的行为注册为带参数的动作，给出清晰的名称和用途。
  只使用有依据的数据。缺少数据时说明限制，仅在用户接受时使用并标明模拟数据。
  长期可用的控件使用原生交互或 addEventListener，勿用临时 fx.listen。innerHTML 中的 script 不执行。
  需要在交付时检查内容的 canvas 标 data-require-content。允许初始空白的输入画布不加这个标记。
  需要观察手绘的区域可标 data-drawing。
- scene.registerAction(name, async (args,fx)=>{...}, 简介含参数说明)，scene.perform(name,args)。
  scene.state 是可更新的小型世界状态，存放当前活动、姿态等有用信息，不放隐私或源码。
- scene.on('thinking', active=>{...}) 表达倾听、思考和恢复，typing 同理，idle 是闲下来。
  尽量为角色设计有生命感的等待反应。不要固定同一套形象。保留静默与留白。
"""

EDIT_GUIDE = """
根据实际目标交付最小改动，引用其他界面的外观时不要借用它的数据。已查清就停止查询。
长效交互用 scene.listen(元素或名称,'click',fn) 原地替换，scene.cleanup(fn) 随同 scope 更新时清理。
behavior 返回的 managedEvents 只列托管事件。multiple 表示可能重复，按 initializer 编号查来源。
scene.release(元素,['事件名']) 只移除确定要替换的旧行为。拖动可用 scene.drag(元素)。
标准入口和面板用单个持久 define，在同步初始化时先建内容再调用 scene.panel，勿叠加手写手势。
{"ops":[{"op":"define","name":"动作名","scope":"稳定名称","persist":true,"code":"/*创建面板*/ scene.panel('入口ID','面板ID','关闭按钮ID'); /*绑定表单，最后再 await 读取*/"}]}
独立应用在此 define 内加自己的 binding。操作名从 scene.invoke 字面量推导。
自制交互在 scene.probes 声明真实开合或拖动检查。仅用 listens 核对托管事件，不能证明完整交互。
"""


CONTINUE_PROMPT = """
已有活跃世界。只完成本轮用户要求。纯聊天省略 scene。查看、解释和修改分开，旧任务不自动续做。
原地操作用 scene.ops。新地点用 scene.html，保留原地点。重访用 scene.return_to 指向目录中的 id，最近一处在末尾。
先用本轮摘要，查内容用 text，查入口用 find，修复行为先查 behavior。不同目标合并检查，信息够用就交付。
评价画作时看即时缩略图和轨迹，必要时查 drawing，不要臆测。先核实实际对象，台词和描述不能证明已完成。

按顺序提交 ops，可用 after_ms 相对等待。用稳定 id 保留原有角色、地点、物件、输入值和数据来源。
- create 在 target 父元素（默认 body）添加一个 html 节点，name 可注册新名。replace 替换节点，remove 移除。
  update 用 text、style 或 attrs。结构默认保留，简单文字、属性、样式、命名创建和删除自动核验。
- call 的 name 必须来自可直接调用的动作，参数放 args。animate 用 target、keyframes、duration 毫秒，结束后复原。
- define 传 name、code。只写 async function(args,fx,scene) 的函数体，勿套函数或 script。默认立即运行并保留定义，
  run:false 只安装，retain:false 只执行，不能同时关闭。持久功能用 persist:true 和稳定 scope，刷新时依序重新初始化，
  scene.restoring 时跳过一次性表演。时间默认值在运行时生成。保持初始化可重复，不叠加监听或另抄数据。
- 临时表演用 persist:false 的 define、call 或 update，下一轮清理外观。异步资源用 fx.cleanup(fn)、fx.layer、
  fx.listen、fx.later、await fx.wait(ms) 或 await fx.animate(元素,关键帧,毫秒) 管理。累计等待不超过 8 秒。
- 标准快捷入口用 scene.panel('入口ID','面板ID','关闭按钮ID')，传字面量 ID，关闭按钮可省。复用或创建入口，
  面板默认收起，自动处理居中、开合、拖动并测试。单个持久 define 这样初始化时省略 expected 和 probes。
- 其他持久脚本或复杂修改先写 scene.expected 验证真实效果，再写同级 ops。例如 {"target":"入口","check":"visible"}。
  收起用 hidden，托管监听用 listens + property 事件名，CSS 用 style + property + equals。已知值优先 equals，
  changed 适用于已有对象属性变化或新增。可读 DOM 属性、textContent、hidden、display、注册对象及 $state 自有标量。
  不设虚假的完成标记。需要异步结果必须 await。新页面可检查初始状态。返回不附检查。
失败后仅在明确要求修正时重试。不能确认的操作勿宣称完成。
"""
