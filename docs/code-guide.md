# 代码导读

从一次对话跟到最终存档。查模块和接口用[架构索引](architecture.md)，查具体故障可直接跳到[排查表](#debug)。源码链接指向文件，按函数名定位。

<a id="walkthrough"></a>
## 跟一次请求

假设书房已有 `id="lamp"` 的灯。用户说「把灯调成暖色，以后看书我都喜欢暖光」。下面是一条可能的成功路径。灯的颜色通过场景存档恢复，阅读偏好通过记忆召回。

```mermaid
sequenceDiagram
    participant B as 浏览器外壳
    participant F as 页面沙箱
    participant S as FastAPI
    participant A as Agent
    participant M as 模型
    B->>F: snapshot
    F-->>B: 对象、动作和现场摘要
    B->>S: /scene/ws 本轮消息和 world
    S->>A: render_scene
    A->>M: 历史、设定、记忆、现场及工具
    opt 摘要不足
        M-->>A: inspect_world
        A->>B: 经 WebSocket 查询对象
        B-->>A: 检查结果
        A->>M: 继续本轮
    end
    M-->>A: respond_to_user
    A->>B: apply 回答和修改
    B->>F: 更新并核验灯的颜色
    F-->>B: 执行结果
    B->>S: PATCH /scene/state
    S-->>B: 新存档版本
    B-->>A: 画面和存档回执
    A->>A: 分别记录对话、偏好和写入结果
    A-->>S: SceneResponse
    S-->>B: done
```

模型可一次性提交以下参数。只有无法从摘要定位灯时，才需要先检查页面。

```json
{
  "answer": "调暖了。",
  "scene": {
    "ops": [{"op": "update", "target": "lamp", "style": {"backgroundColor": "#ffc473"}}]
  },
  "memory_save": ["用户看书时喜欢暖光。"]
}
```

<a id="start"></a>
<a id="protocol"></a>
## 四个断点

| 位置 | 看什么 |
| --- | --- |
| [scene.js](../src/my_agent/static/scene/scene.js) 的 `requestScene` | 是否已恢复存档、校准视口，是否发送了当前地点和最新摘要 |
| [agent.py](../src/my_agent/agent.py) 的 `_run_turn` | 本轮来源、真实用户原话、历史、预检索、工作区绑定与模型可用工具 |
| [runtime.js](../src/my_agent/static/scene/runtime.js) 的 `apply` | 执行哪条操作，目标是否存在，有没有触发检查或回滚 |
| [places.js](../src/my_agent/static/scene/places.js) 的 `commit` 和 `upload` | 哪些操作进入 `changes`，服务端返回的版本是否推进 |

[`live_scene`](../src/my_agent/server.py) 用 `asyncio.to_thread` 运行同步 Agent。工作线程通过 `run_coroutine_threadsafe` 把浏览器命令交给事件循环，等待回执时仍可处理存档 HTTP 请求。日志中的 WebSocket `accepted` 只代表握手成功。

<a id="agent"></a>
<a id="context"></a>
## 一轮如何结束

[Turn](../src/my_agent/turn.py) 维护两份数据。`messages` 给本轮模型使用，含环境、检查和修正尝试。`history` 保存用户原话、允许回放的工具及其回执和最终答复，去掉场景代码。调试轨迹另存。

1. `Agent._iterate` 组织模型请求。`Turn._parse` 先检查整批调用名和参数格式，`accept` 再调用处理器。工具另有自己的业务校验，已执行的写操作不会随其他工具失败一起撤销。
2. `previous_batch` 识别连续相同的工具与参数。工作区和调度器使用 `ToolFailure` 按工具名、目标和错误码识别重复失败。后续查询成功不会掩盖未完成的写入。`turn.reason` 记录要求模型直接回答的原因。
3. `respond_to_user` 是最终回答入口。若同批还在执行查询，会先让模型读取工具结果。一次提交多个回答时只保留最后一个。
4. 沉浸模式额外经过 [SceneDelivery.submit](../src/my_agent/scene.py)。它根据浏览器结果决定是否修正、保留文字、暂扣相关记忆候选，或转交已存档地点的规划。具体限制见[一轮对话](scene-runtime.md#一轮对话)。
5. `_remember` 分阶段保存对话、长期事实和回执。`finally` 结束对调度器的占用并保存调试记录。开场和没有有效答复的轮次不保存为普通聊天。

<a id="tools"></a>
### 工具从哪里来

[默认注册表](../src/my_agent/tools/__init__.py) 提供记忆、助手设定和回答工具。`Agent` 初始化时加入 [`schedule`](../src/my_agent/scheduler/model.py) 和 [`workspace`](../src/my_agent/workspace/tool.py)。`scene_tools` 按请求裁剪工具，开场只开放回答，已有页面的对话可临时增加 [`inspect_world`](../src/my_agent/world.py)。

- [ToolContext](../src/my_agent/tools/base.py) 提供用户身份、本轮消息、近期原话、请求标识和轨迹。模型参数不能决定以谁的身份执行。
- `ToolResult.content` 供模型读取，`data` 供程序处理，`final` 表示最终结果。`replay_intermediate=False` 可将工具中间结果限定在本轮。
- 若缺的是页面动作，先看沙箱的 `registerAction` 或 `define`。要持久读写用户数据，先看[工作区](workspace.md)。确需扩展 Python 能力时参考 [`test_custom_tool_can_be_registered`](../tests/test_agent_loop.py)。

<a id="memory"></a>
<a id="storage"></a>
## 记忆回放

| 阶段 | 代码与数据 |
| --- | --- |
| 检索 | [FastEmbed](../src/my_agent/memory/embedder.py) 本地编码，[MemoryStore.search](../src/my_agent/memory/store.py) 按用户查 Qdrant。默认排除已被更正的事实 |
| 检索判断 | 沉浸对话按当前输入预检索一次。候选可能无关。模型结合前文还原追问，核对说话人、事实主体、时间和来源。需要个人背景且依据不足时主动调用 `search_memory`，多个互补查询可以放在同一批 `queries` 中。依据充分或无需背景时可直接回答 |
| 召回元数据 | [hit_view](../src/my_agent/tools/memory.py) 保留 ID、分数、写入时间、优先级、召回记录和更正关系。只有显式 `search_memory` 更新召回计数，预检索和写前去重不计入 |
| 写入 | `_save_facts` 先在本批候选中去重，再与已有记录比较。新事实写入成功后才记为 `written`。`skipped` 带匹配 ID 和原因 |
| 存储 | [recent_context](../src/my_agent/memory/short_term.py) 按时间排列历史。`chat_turns.prefetch` 保存当轮沉浸预检索，`turn_memory_stats.results` 按候选顺序记录结果。没有写入统计的候选标为 `unconfirmed` |
| 回放 | [构建模型历史](../src/my_agent/memory/replay.py)时去掉旧的自动候选，已交付且只有正文的回答还原为助手消息。保留用户原话、主动查询及其空结果和命中顺序、更正、写入和操作回执。原始消息和调试记录不变，无需迁移 |
| 去重 | [pack_recall](../src/my_agent/memory/replay.py) 只在本次请求中提取相同 ID 的共有字段。历史与预检索用 `M` 编号。沉浸对话当轮主动查询的重复结果可单独用 `Q` 编号，仅在加上索引后仍能缩短请求时启用。每次命中的分数和变化字段留在原查询。保存的查询回执仍是完整结果，临时 `ref` 不能代替真实 ID 做更正 |

`correct_memory` 先写新事实，再把旧事实标为 `superseded`。中途失败需核对新旧记录，查历史可传 `include_superseded: true`。助手称呼和语气走[独立版本表](../src/my_agent/memory/assistant_profile.py)，回滚会追加一版。

切换嵌入模型前要检查向量维度和已有数据来源。修改 `EMBED_MODEL` 或 `EMBED_DIM` 不会自动重算已有向量。

[`Turn.model_messages`](../src/my_agent/turn.py) 只在首次选择工具时提示如何判断是否检索。拿到主动查询结果后改为提示核对依据，确实缺少另一项必要事实时仍能继续查。开场和只允许最终回答的阶段不注入检索提示。

调试台按查询条数分别显示「预检索」和「主动查询」。一次 `search_memory` 提交两条查询会增加两次主动查询，通常只需一次后续模型调用。旧场景缺少预检索回执时先显示合计，展开后用原始轨迹核对。轨迹也已清理时保留合计。

比较预检索效果时，逐轮固定原时间、设定、历史、界面和工具，开关两组只改变是否提供当轮候选。交替调用顺序，禁用写入、召回计数和真实交付，实验回复不进入下一轮。分别比较主动查询覆盖的轮数、查询内容、回复的事实依据和模型调用量。主动查询次数不能代表回答正确率。

<a id="browser"></a>
<a id="archive"></a>
## 页面与存档中的标识

| 标识 | 核对对象 |
| --- | --- |
| `world.current.id`、`pages[].id` | 持久地点。返回时比对目标、`restored` 和 `active` |
| `world.version` | 当前 iframe 实例，防止迟到的命令作用于新页面 |
| `revision` | 当前用户整条路线的存档版本，防止旧标签页覆盖新记录 |
| `binding.version` | 工作区应用版本，独立于页面版本 |
| WebSocket 命令 `id`、`tool_call_id` | 前者配对浏览器回执，后者配对模型工具调用 |
| `run_id`、`turn_id` | 前者定位调试记录，后者关联已写入的对话。调试台卡片顶部的「对话 ID」对应 `chat_turns.id`，没有关联对话时不显示 |

<a id="debug"></a>
## 按症状排查

先在调试台选择同一用户和来源，按时间找执行记录。依次核对模型原始输出、实际交付、工具回执、候选和写入。需要重现时用独立测试账号，在浏览器网络面板保留请求日志。

| 现象 | 先检查 |
| --- | --- |
| 服务启动就失败 | 环境配置、本地嵌入模型、PostgreSQL 连接与表结构、Qdrant 可用性 |
| `tool_failed` 或 `incomplete` | 对照工具名、参数完整性、错误码和停止原因。前者可能已交付失败说明，后者没有有效最终答复。重试前核对已执行的写入 |
| `recovered` | 工作区或调度操作已提交，最终回复按回执恢复。先查 `committed`、影响行数和 `fallback`，不要重发原委托。JSON 错误带位置和总长，结合 `finish_reason` 判断是否耗尽输出预算 |
| `partial` 或「说做了却没变化」 | 调试台分开展示执行、效果核验和存档。比对 `apply` 的 `checks` 与回执中的 `completed`、`verified`、`persisted`。零项核验无法证明页面已变。失败时区分执行前拒绝、`rolledBack` 和结果不明。自主活动另看 `execute` 和 `confirm` |
| `degraded` 或怀疑没记住 | 查 `warning.stage` 和写入回执。「核对最近六轮记忆」（`GET /scene/memory-status`）显示的当前有效匹配数无法证明某一轮新增了该事实 |
| 刷新后丢了改动 | 先查 `PATCH/PUT` 是否成功，再比对 `GET /scene/state` 的版本和 `changes`。区分[可重放修改](scene-runtime.md#场景存档)、标签页草稿和工作区记录 |
| 按钮失效或数据为空 | 用 `behavior` 查看监听与冲突，用 `initializer` 追溯初始化。比对 `probes` 与 `tested` 确认是否验证过交互，再查 `scene.invoke` 的应用版本与读取结果 |
| 系统通知没有出现 | 看宿主 `host` 回执和账号开关。站点已允许但当前账号未开启时是 `disabled`。测试已请求与浏览器报告展示分开记录 |
| 画布或动作异常 | 查[现场摘要与画布采样](scene-runtime.md#画布和刷新)、可视边界和目标对象。沙箱不能提供完整桌面截图 |
| 到期没有消息 | 先核对登记回执和[任务类型、暂停、额度、租约](scheduling.md#固定提醒和定时决策)。重新展开调试详情可读取首次固定投递的站内确认和浏览器反馈。旧记录没有投递标识时无法回填，静默决策也可能是成功执行 |
| WebSocket 断开 | `1008` 先查来源和首条消息格式，`1011` 查服务端异常、超时和回执。存档 HTTP `409` 时重新读版本，`422` 时检查提交结构 |

<a id="change"></a>
## 用测试读代码

- [普通聊天](../tests/test_agent_loop.py)的 `test_search_then_respond` 和[场景对话](../tests/test_world.py)的 `test_live_inspect_repair_and_memory_are_scoped_to_one_turn` 适合单步跟踪。`make_agent` 和 `FakeMessage` 可预设模型输出并核对调用次数。
- [记忆回放](../tests/test_memory_replay.py)、[更正](../tests/test_memory_correction.py)、[去重](../tests/test_memory_dedup.py)验证不同阶段的数据。
- [跨轮委托](../tests/test_reminder_dialogue.py)、[调度](../tests/test_scheduler.py)和[工作区](../tests/test_workspace.py)覆盖授权、并发、取消和恢复。
- [浏览器回归](../tests/scene_browser.cjs)在实际 iframe 中验证动作、刷新、调试台和计划。模拟模型不会评估真实生成质量。统一运行方式见 [README](../README.md#验证)。
