"""一次沉浸交互内的浏览器工具和操作协议。"""

import json
from collections.abc import Callable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from my_agent.tools.base import Tool, ToolContext, ToolResult
from my_agent.workspace.models import Binding


class Place(BaseModel):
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
    code: str | None = Field(default=None, max_length=16000)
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
    check: Literal["exists", "visible", "removed", "changed", "equals"] = "equals"
    property: str | None = Field(default=None, min_length=1, max_length=64)
    equals: bool | int | float | str | None = None

    @model_validator(mode="after")
    def valid_check(self):
        if not self.target.strip():
            raise ValueError("缺少验证目标")
        if self.check in ("equals", "changed"):
            if not self.property or not self.property.strip():
                raise ValueError("需要单个可读属性")
        elif self.property is not None:
            raise ValueError("此项检查不使用属性")
        if (self.check == "equals") != (self.equals is not None):
            raise ValueError("仅 equals 检查需要提供比较值")
        if isinstance(self.equals, str) and len(self.equals) > 512:
            raise ValueError("比较值过长")
        return self


class ActionPlan(BaseModel):
    binding: Binding | None = Field(default=None, exclude_if=lambda value: value is None)
    ops: list[Operation] = Field(max_length=20)
    expected: list[Expectation] | None = Field(default=None, min_length=1, max_length=6)


# 只给当前连接的 Agent 调用，不在全局工具表上挂载浏览器对象。
Browser = Callable[[str, dict], dict]


MAX_INSPECTIONS = 3


class WorldInspector:
    """单次对话的页面读取预算，包含同一批中并列的请求。"""

    def __init__(self, browser: Browser):
        self.browser = browser
        self._seen: set[tuple[str, str | None, int]] = set()
        self._targets: dict[tuple[str, str | None], int] = {}
        self.reads: list[dict] = []
        self.stop_reason: str | None = None

    def inspect(self, args: dict, ctx: ToolContext) -> ToolResult:
        result = self._read(args)
        ctx.trace.append({"type": "inspect", "result": result.content})
        return result

    def _read(self, args: dict) -> ToolResult:
        kind = args.get("kind")
        target = None if kind == "world" else args.get("target") or None
        offset = args.get("offset", 0)
        if (
            kind not in ("object", "action", "drawing", "world")
            or (target is not None and not isinstance(target, str))
            or type(offset) is not int
            or offset < 0
        ):
            self.stop_reason = "无效的页面查询"
        key = (kind, target, offset)
        if not self.stop_reason and key in self._seen:
            self.stop_reason = "重复页面查询"
        if self.stop_reason:
            return ToolResult(content="没有继续读取。请使用已有页面信息直接回答。")

        self._seen.add(key)
        result = self.browser("inspect", args)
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
        remaining = MAX_INSPECTIONS - len(self._seen)
        if not remaining:
            self.stop_reason = "页面查询上限"
        return ToolResult(
            content=json.dumps(
                {**result, "remaining_inspections": remaining}, ensure_ascii=False
            )
        )

    def tool(self) -> Tool:
        return Tool(
            name="inspect_world",
            description=(
                f"查看一处细节，每条用户消息最多读取 {MAX_INSPECTIONS} 次。"
                "优先用 object 定位注册名、元素 id 或选择器。不要逐页遍历整个世界。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["object", "action", "world", "drawing"],
                    },
                    "target": {
                        "type": "string",
                        "description": "对象、图层或动作名，world 或当前 drawing 时可省略",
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
    return {
        "type": "object",
        "description": "同一次回答里声明意图并提交对应操作。ops、html、return_to 只选一项。",
        "required": ["intent"],
        "properties": {
            "intent": {
                "type": "string", "enum": ["talk", "act", "enter", "return"],
                "description": "talk 仅对话，act 原地操作，enter 创建新地点，return 恢复已有地点。",
            },
            "ops": {
                "type": "array",
                "items": Operation.model_json_schema(),
                "maxItems": 20,
            },
            "expected": {
                "type": "array", "minItems": 1, "maxItems": 6,
                "items": Expectation.model_json_schema(),
                "description": "可选，仅用于 act。所有检查都应在最后一步完成时成立。",
            },
            "html": {"type": "string"},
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

CONTINUE_PROMPT = """
已有活跃世界。根据语义、上下文和地点目录决定本轮意图，在一次回答的 scene 中直接提交：
- 仅交流、回忆、假设、否定或需要澄清时 {"intent":"talk","ops":[]}，不声称执行了操作。
- 原地行动用 intent="act" 和非空 ops。不要用原地操作清空或遮住整个地点。
- 创建新地点或明确要求重绘整页，用 intent="enter" 和完整 html，原地点将保留。
- 重访目录里的地点用 {"intent":"return","return_to":"目标id"}，直接恢复，不重新绘制。
  依据当前地点、历史顺序、标题和物件选择，最近一处是历史末项，开场是首项。
  不编造目标 id 或物件，不能确定时留在原处询问。不要为了选地点额外调用检查工具。
act 可附 expected 验证关键结果。存在、可见、移除用 {"target":"对象名","check":"visible"}，
check 可为 exists/visible/removed。比较单个属性用 {"target":"对象名","property":"属性","equals":值}
或 {"target":"$state","property":"字段","check":"changed"}。只用已知的 scene.state 字段、
注册对象的自有标量、DOM 的 textContent、hidden 或属性字符串。不需要验证时省略 expected。
依赖异步结果必须在动作里 await；浏览器自动确认操作完成数及实际地点，不必再次检查。
保留用户熟悉的助手形象，用户没有要求换形象时，增加道具和组件优先局部操作。
用户让你评价画作时，阅读本轮摘要里的即时像素缩略图与指针轨迹，必要时调用 inspect_world(kind="drawing")。
从实际观察到的形状、位置与线条出发。除非用户要求分析数据，用简短自然的日常语言，不要念坐标或工具信息。
无法辨认时说清楚，别假装看到了。当前摘要优先于历史中的动作描述，特别是上轮失败后。
不要重复开场。日常聊天直接采用 talk。不用输出 HTML、已有代码或重复台词。
需要行动时，按顺序填 scene.ops，每个操作可有 after_ms 表示相对前一步的等待毫秒数：
- call: name 只能取自摘要「可直接 call 的动作」，args 是参数对象。args{...} 是此前成功调用的参数名和类型。
  只有用户委托修改时才可写入或删除用户数据。单纯咨询不代为操作。不要猜参数或把数组拆成多次调用。
  列表为空或没有这个动作时不要猜名字，直接用 animate 或 define。
- animate: target 是注册名、id 或 CSS 选择器，keyframes 为 Web Animations 关键帧数组，duration 毫秒。
  仅包含变换的关键帧用相对位移叠加。动画结束恢复原样，持久改变请另用 update。
- create: target 是父元素（默认 body），html 为一个新节点，name 可注册新名。replace 替换指定节点。
  update 改 target 的 text、style 或 attrs。remove 移除 target。SVG 子节点直接写 SVG 标签。
- define: name、description、code。code 只写 async (args,fx) 的函数体，非函数声明、不含 script 标签。
  可用 scene、document、args。新动作默认立即执行一次并在本世界保留，同轮不用再 call。
  run:false 只安装，retain:false 一次性。fx.animate 返回 Promise，可直接 await。
  优先使用 fx.animate(元素或名称,关键帧,毫秒), await fx.wait(ms), fx.later(fn,ms),
  fx.listen(元素,事件,fn), fx.layer(name,绘制函数), fx.cleanup(fn) 管理可中断的临时效果。
  仅装饰性动画可以启动后直接返回。每轮合计等待不超过 8 秒。
  scene.state 只存当前实例的运行状态。动作代码不要存入用户记忆或助手设定。
  保存的动作下次直接 call。不要用脚本清空整个页面。不要写无限循环或修改运行环境。
刷新或重建地点时按顺序恢复用户通过对话做的修改。改布局、外观、增删部件优先用
create/update/replace/remove，默认保留，临时道具标 persist:false。animate 不重放。
用 define 或 call 修改页面、创建组件、绘制需要保留的内容、绑定长期交互时，必须在该操作上标
persist:true，写成在原页面上重建的初始化代码。只做一次性动作时不标。默认只恢复保留的 define
定义，不重新执行动作。恢复中 scene.restoring 为 true，跳过入场表演、声音和其他一次性副作用。
使用稳定的 id 定位持久内容，避免依赖临时道具、随机值和上次对话的台词。不要保存敏感信息。
摘要不足时才调用 inspect_world 查询具体对象、动作源码或 world 中的 DOM 片段。
每段最多 5000 个字符。优先查询需要操作的元素，不要遍历所有内容。length 是总长度，
remaining_inspections 是剩余读取次数。能定位目标就直接提交回答和操作，不必读完整页。
执行失败时根据最新摘要修复，rolledBack=true 表示本轮尝试已回退，重新给出完整的简化操作。
修正时保持原意图，不要重复失败的动作。无法完成时改用 talk 和空 ops，诚实说明情况。
"""
