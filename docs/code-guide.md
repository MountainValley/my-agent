# my-agent 代码导读

本导读涵盖当前代码及第一阶段的自主计划与定时提醒，示例使用虚构账号 `guide-demo`。源码链接标出了关键位置，代码变化后可以按函数名重新定位。

在沉浸页面中，Python 把用户的话、记忆和当前页面信息交给模型，浏览器把模型提出的操作变成实际画面。浏览器会把执行结果告诉 Python，还会单独提交需要保存的页面。**画面已经改变，存档仍可能写入失败。**

[PostgreSQL 工作区](workspace.md)负责通过对话生成的应用数据。场景存档里保存绑定和重建页面的代码，表、索引和业务记录保存在对应工作区的 Schema 中。

可以按你想解决的问题选择阅读顺序。

| 想弄清什么 | 最短阅读路线 |
| --- | --- |
| 发出一句话，助手经历了什么 | [跟一次请求](#walkthrough) → [Agent 怎样做决定](#agent) → [模型能使用什么工具](#tools) |
| 页面为什么会变，刷新后又从哪里来 | [页面如何执行](#browser) → [刷新和存档](#archive) → [按症状排查](#debug) |
| 准备自己改代码 | [启动与目录](#start) → [接口与消息](#protocol) → [修改位置与测试](#change) |
| 助手如何自主安排活动、处理用户提醒 | [计划与调度](scheduling.md) |
| 想弄清助手怎么记住我 | [哪些信息会给模型](#context) → [记忆与设定](#memory) → [数据存放位置](#storage) |

如果你已经在运行服务，可以直接从下一节开始。首次搭建环境见 [README](../README.md)。需要逐项查看浏览器动作参数时，配合[沉浸交互运行协议](scene-runtime.md)阅读。

<a id="walkthrough"></a>

## 1. 跟一次请求，看看「把灯调成暖色」走过哪些代码

假设用户已经在书房里。模型上次生成的页面里有一个元素 `<div id="lamp">`，灯光由它的背景色表现。用户这次说「把书房的灯调成暖色，以后我看书都喜欢暖光」。

这里同时有一个**页面修改**和一个**个人偏好**。两件事可以在同一条回答里完成，之后却由两套不同的机制恢复。

### 1.1 先看成功路径

```mermaid
sequenceDiagram
    participant UI as 外层页面 scene.js
    participant Frame as 生成页面 runtime.js
    participant API as FastAPI server.py
    participant A as Agent
    participant M as 对话模型
    participant DB as PostgreSQL 和 Qdrant
    UI->>Frame: snapshot 读取当前画面
    Frame-->>UI: 摘要与可用动作
    UI->>API: WebSocket 发送消息和 world
    API->>A: render_scene
    A->>DB: 读历史、助手设定和相关记忆
    A->>M: 发送上下文和本次可用的工具
    opt 摘要不足
        M-->>A: inspect_world 查询灯
        A->>API: 请求浏览器检查
        API->>UI: inspect
        UI->>Frame: 获取元素信息
        Frame-->>UI: 元素及位置
        UI-->>API: 查询回执
        API-->>A: 查询结果
        A->>M: 补充查到的信息
    end
    M-->>A: respond_to_user 提交回答和修改
    A->>API: apply_scene 通过浏览器回调提交
    API->>UI: apply
    UI->>Frame: 执行 update
    Frame-->>UI: 执行成功
    UI->>API: PATCH 或 PUT /scene/state 提交场景
    API->>DB: 按版本更新 PostgreSQL
    API-->>UI: 新存档版本
    UI-->>API: WebSocket 回执 ok
    API-->>A: 确认操作结果
    A->>DB: 写对话，检查并保存新偏好
    A-->>API: 返回 SceneResponse
    API-->>UI: done 确认结束
```

图中显示的是一条可能的执行路径。模型能从摘要里确定目标时可以省略查询。下面的 JSON 都是便于对照源码的示例，模型每次给出的文字和操作可以不同。

### 1.2 浏览器把当前画面带上

输入入口在 [scene.html](../src/my_agent/static/scene.html)。[表单提交处理器](../src/my_agent/static/scene/scene.js#L347) 取得文字后调用 [`requestScene()`](../src/my_agent/static/scene/scene.js#L251)。只要当前已有画面，它先让沙箱生成一份新摘要，再由 `runTurn()` 建立 WebSocket。

```json
{
  "user_id": "guide-demo",
  "message": "把书房的灯调成暖色，以后我看书都喜欢暖光",
  "viewport": {
    "width": 1280,
    "height": 800,
    "input_space": 104,
    "reduced_motion": false
  },
  "world": {
    "version": "instance-7",
    "revision": 3,
    "summary": "可直接 call 的动作 无\n对象 desk:MAIN, lamp:DIV",
    "current": {"id": "study", "title": "书房", "objects": "desk, lamp"},
    "history": []
  }
}
```

服务端从 `chat_turns` 回放最近对话。`world.summary` 反映用户刚刚操作过的页面，例如助手关灯后，用户又点亮了灯。浏览器去除台词槽里的当前回答，保留控件和用户交互的结果。只有开场、自主发言或未写入对话的台词才需要单独补入摘要。

### 1.3 Python 组装上下文，模型选择怎么做

[`live_scene()`](../src/my_agent/server.py#L184) 把请求验证为 `SceneRequest`，把可以联系这台浏览器的函数传给 [`Agent.render_scene()`](../src/my_agent/agent.py#L217)。随后进入普通对话和沉浸页面共用的 [`_run_turn()`](../src/my_agent/agent.py#L224)。

模型若需要了解灯的尺寸和具体写法，可以先请求 `inspect_world`，参数为 `{"kind":"object","target":"lamp"}`。查到后，模型可以调用一次 `respond_to_user`，传入下面的参数。

```json
{
  "answer": "灯光调暖了。以后你看书，我就记得用这个色调。",
  "scene": {
    "intent": "act",
    "ops": [
      {
        "op": "update",
        "target": "lamp",
        "style": {"backgroundColor": "#ffd49a"}
      }
    ]
  },
  "memory_save": ["用户看书时偏好暖色灯光。"]
}
```

读懂这里的嵌套关系很重要。`respond_to_user` 是模型调用的 Python 工具，`scene` 是工具的一个参数，`update` 是浏览器理解的操作名，`lamp` 是当前文档里的元素。四者分别在不同的位置解释。

### 1.4 浏览器确认画面，服务端记录结果

1. [`apply_scene()`](../src/my_agent/scene.py#L92) 检查操作计划，再通过此次请求的 `browser` 回调发送 `apply`。此时发给浏览器的载荷只有 `answer` 和 `scene`，不包含 `memory_save`。
2. [`execute()`](../src/my_agent/static/scene/scene.js#L187) 核对画面实例，把操作交给 iframe。沙箱内 [`apply()`](../src/my_agent/static/scene/runtime.js#L606) 调用 `run()` 和 `edit()`，找到灯并设置样式。
3. 浏览器执行成功后，[`places.update()`](../src/my_agent/static/scene/places.js) 把这次 `update` 记在当前地点的 `changes` 里。`places.commit()` 尝试同步到 PostgreSQL。随后浏览器通过 WebSocket 返回执行回执。
4. Agent 收到结果后，把本轮有效消息写到 `chat_turns`，再通过 [`_save_facts()`](../src/my_agent/agent.py#L424) 对新偏好去重，必要时写入 Qdrant。最后服务端发送 `done`，关闭这条连接。

**怎么判断出了哪类问题？** 刷新书房后灯又变白了，先检查存档里的 `changes`。换到新地点后助手忘了阅读偏好，先检查 `memory_save`、去重结果和后续检索。前者需要恢复页面，后者需要找回偏好。

<a id="start"></a>

## 2. 启动、目录与进程

### 2.1 从命令找到入口

从项目根目录运行。需要 Python 3.11 或更高版本、uv、PostgreSQL、Qdrant 和可用的模型配置。首次部署还需按[工作区安装说明](workspace.md#首次安装)初始化数据库并写入 `DATABASE_DSN`。已有 `.env` 时保留原文件。

```bash
# 仅在首次配置时复制样例，随后填写 OPENAI_API_KEY
test -f .env || cp .env.example .env
uv sync

# 使用项目默认的容器名时
docker start postgres_18 qdrant
# 首次部署按安装说明初始化数据库

# 已有服务在运行时无需重复启动
uv run my-agent
```

| 启动顺序 | 读哪段代码 | 发生什么 |
| --- | --- | --- |
| 1 | [pyproject.toml](../pyproject.toml) 的 `[project.scripts]` | 命令 `my-agent` 映射到 `my_agent:main`。`uv.lock` 锁定依赖解析结果 |
| 2 | [`__init__.py`](../src/my_agent/__init__.py) 的 `main()` | 调用 Uvicorn，加载 `my_agent.server:app`，默认监听 `127.0.0.1:8000` |
| 3 | [config.py](../src/my_agent/config.py) | 导入时构造 `settings`，从环境变量和 `.env` 读取配置 |
| 4 | [server.py](../src/my_agent/server.py) 顶部 | 创建 FastAPI、进程内共用的 `Agent` 和 `SceneArchive`，挂载静态资源 |
| 5 | [`Agent.__init__()`](../src/my_agent/agent.py#L176) | 创建模型客户端、本地向量编码器、Qdrant 存储、PostgreSQL 历史与设定存储，组装工具注册表 |

启动阶段就会初始化嵌入模型并连接 PostgreSQL、Qdrant。若连调试台都打不开，先看 Uvicorn 启动日志、模型文件加载、数据库连接和 `core` 表初始化情况。浏览器的输入事件在这个阶段还没有参与。

### 2.2 按职责找文件

```text
my-agent/
├── pyproject.toml · uv.lock · .env.example    依赖、命令入口和配置样例
├── src/my_agent/
│   ├── __init__.py · config.py · server.py    启动、配置和网络接口
│   ├── agent.py                              模型调用预算、对话生命周期和事实保存
│   ├── turn.py                               单轮上下文、工具预检和消息回放
│   ├── debug_log.py                          调试记录与调用轨迹
│   ├── scene.py                              场景请求、上下文、回答校验和交付
│   ├── world.py                              当前世界、操作结构和检查工具
│   ├── scheduler/                            环境、计划、任务、提醒和调用预算
│   ├── scene_archive.py                      场景存档校验和版本更新
│   ├── workspace/                            工作区授权、受限 SQL 和已发布操作
│   ├── memory/                               读写 PostgreSQL 与 Qdrant、生成向量
│   ├── tools/                                模型可调用的函数及其参数说明
│   └── static/
│       ├── index.html                        对话与执行记录调试台
│       ├── scene.html                        沉浸页面外壳
│       └── scene/                            外层控制器、沙箱运行时、存档和绘制
├── scripts/                                  数据库初始化、工作区成员管理和详情保留策略
├── tests/                                    Python 测试和浏览器回归脚本
└── docs/                                     代码导读和运行协议
```

前端使用原生 JavaScript 模块，`scene.html` 直接加载 `/scene-assets/scene.js`。阅读现有页面无需先找前端打包入口。Node 和 Playwright 用于运行浏览器测试。

### 2.3 关键配置

下表是 [Settings](../src/my_agent/config.py) 的默认值。实际运行值可能由本地配置覆盖。所有环境变量名可在 [.env.example](../.env.example) 对照。

| 配置项 | 默认值 | 影响 |
| --- | --- | --- |
| `OPENAI_API_KEY` | 必填 | 传给 Python 中的 OpenAI 兼容客户端 |
| `OPENAI_BASE_URL` / `LLM_MODEL` | `https://api.deepseek.com` / `deepseek-flash` | 对话、工具选择、网页与动作代码生成 |
| `EMBED_MODEL` / `EMBED_DIM` | `BAAI/bge-small-zh-v1.5` / `512` | FastEmbed 编码模型和新集合的向量维度 |
| `QDRANT_URL` / `COLLECTION_NAME` | `http://localhost:6333` / `memories` | 长期事实的存储位置 |
| `DATABASE_DSN` | 必需 | 核心表和工作区共用的 PostgreSQL 连接串 |
| `SHORT_TERM_LIMIT` | `6` | 每次取最近多少轮已保存的对话 |
| `AGENT_MAX_ITERATIONS` | `6` | 一条消息最多进行多少次模型请求，包含最终回答和修正 |
| `TOP_K` / `DEDUP_THRESHOLD` | `5` / `0.90` | 默认检索数量和新事实去重阈值 |
| `ASSISTANT_PROFILE_MAX_CHARS` / `TIMEZONE` | `200` / `Asia/Shanghai` | 助手设定长度和系统提示中的当前时间 |
| `APP_HOST` / `APP_PORT` / `APP_RELOAD` | `127.0.0.1` / `8000` / `true` | Web 服务监听和自动重载 |

容易混淆的两个 `6` 管的是**回看多少轮历史**和**本轮最多问模型几次**。调整其中一个不会改变另一个。浏览器还独立保留最多六个地点。

<a id="protocol"></a>

## 3. 三种对话入口与两条通信通道

### 3.1 先按客户端选择入口

[server.py](../src/my_agent/server.py) 集中声明了 HTTP 路由和 WebSocket 路由。调试台、页面外壳和模型生成的文档是三个不同的页面层次。

| 请求 | 入口函数 | 作用 |
| --- | --- | --- |
| `GET /` | `index` | 返回 [index.html](../src/my_agent/static/index.html)，按用户查看执行记录 |
| `GET /debug/runs?user_id=guide-demo` | `debug_runs` | 读摘要，默认最近 20 条。可用 `source` 筛选，`before` 向前翻页，`after` 从旧到新补齐增量 |
| `GET /debug/runs/{run_id}?user_id=guide-demo` | `debug_detail` | 按用户和记录 ID 读取执行详情，身份不匹配时返回 404 |
| `POST /chat` | `chat` | 接收 `user_id`、`message`，返回 `answer` 和 `trace` |
| `GET /scene?user_id=guide-demo` | `scene_page` | 返回 [scene.html](../src/my_agent/static/scene.html) 外壳。浏览器读 URL 里的身份 |
| `GET /scene-assets/...` | `StaticFiles` | 提供外壳与沙箱使用的 JS 和 CSS |
| `POST /workspace/invoke` | `invoke_operation` | 按工作区、应用与版本执行已发布的操作，校验成员权限并处理写入回执 |
| `GET /scene/state?user_id=guide-demo` | `load_scene` | 读取场景版本和地点列表。当前台词命中最近对话时附带 `recorded: true`，没有存档时返回版本 0 和空列表 |
| `PUT /scene/state?user_id=guide-demo` | `save_scene` | 以旧版本号提交完整地点列表。成功返回新版本号，过期写入返回 409 |
| `PATCH /scene/state?user_id=guide-demo` | `patch_scene` | 原地操作只提交最新地点描述、台词和新增修改。检查当前地点与版本，成功后同样推进版本 |
| `WS /scene/events` | `Service.connect` | 站内提醒推送、环境同步、活动领取与执行确认 |
| `GET /scene/agenda`、`POST /scene/agenda` | `Service.view`、`Service.control` | 查看计划、暂停、恢复、取消、确认消息 |
| `GET /scene/memory-status` | `memory_status` | 查询最近六轮记忆提取、写入和匹配数 |
| `WS /scene/ws` | `live_scene` | 沉浸页面的实时通道，一条用户消息建立一条连接，允许中途检查与提交画面 |

**调试台。** [`send()`](../src/my_agent/static/index.html#L400) 调用 `/chat`，后端通过 `chat_run()` 返回回答和执行轨迹。前端用响应头 `X-Debug-Run-Id` 与列表去重。`load()` 从服务端拉取当前用户的记录摘要，页面可见时每 8 秒检查增量。展开详情后，`groupTrace()` 和 `renderSteps()` 按模型调用分组。`clearUI()` 只清掉调试台上的展示。`enterScene()` 用相同的用户 ID 另开沉浸页面，返回时也保留该身份。

**实时交互。** [`runTurn()`](../src/my_agent/static/scene/scene.js#L206) 建立 WebSocket。模型的动作计划要经过浏览器执行，所以一条连接内可以多次往返。用户下一次发送消息时会创建新连接，已经显示的 iframe 可以继续存在。

### 3.2 浏览器外壳连接两端

```text
Python /scene/ws   ⇄   scene.js 外层页面   ⇄   frame.js 持有的 MessagePort   ⇄   iframe 中的 runtime.js
                                │
                                └── HTTP GET / PUT / PATCH /scene/state   ⇄   PostgreSQL
```

WebSocket 连接 Python 和外层页面。`MessageChannel` 负责外层页面和沙箱之间的消息转发。两边都出现 `apply` 和 `inspect`，调试时先确认当前停在哪一段。

| 消息 | 去向 | 读代码时注意 |
| --- | --- | --- |
| 初始请求 | 浏览器 → 服务端 | 带身份、视口和可选的消息、世界摘要 |
| `snapshot` | 外壳 → iframe | 发送本轮请求前，先取当前画面。这个内部命令不经过服务端 |
| `inspect` | 服务端 → 外壳 → iframe | 读取一个对象、动作、绘图区或页面片段 |
| `apply` | 服务端 → 外壳 | 整页交给 `showPage()`，返回地点交给 `goBack()`，局部动作交给 iframe |
| 执行回执 | 外壳 → 服务端 | 原样带回 `id`、`version`，用 `ok` 标记结果。画面成功时必须返回 `active`，局部操作还需 `completed` |
| `done` | 服务端 → 外壳 | `applied` 表示已交付，`recorded` 表示已保存到对话历史。成功时不再重复发送回答 |

以第 1 章的灯光设置为例，在网络面板中可以看到这样一对消息。`id` 和实例标识为示意值。

```json
{
  "type": "apply",
  "id": "command-9",
  "version": "instance-7",
  "payload": {
    "answer": "灯光调暖了。以后你看书，我就记得用这个色调。",
    "scene": {"ops": [{"op": "update", "target": "lamp", "style": {"backgroundColor": "#ffd49a"}}]}
  }
}
```

```json
{
  "id": "command-9", "version": "instance-7", "ok": true,
  "active": "study", "completed": 1, "verified": 0,
  "persisted": true, "place": "study", "revision": 4
}
```

### 3.3 为什么 Python 在请求模型时还能和网页来回通信

[`live_scene()`](../src/my_agent/server.py#L184) 是异步函数。Agent、向量检索及模型客户端主要使用同步接口。两个方向各有一个转换点。

- `asyncio.to_thread(agent.render_scene, ...)` 把同步工作交给线程，使事件循环可以继续处理 WebSocket。
- 线程里的 `browser(kind, payload)` 用 `asyncio.run_coroutine_threadsafe()` 把 `exchange()` 送回原事件循环。`exchange()` 发出命令并等待回执，线程拿到结果后继续运行 Agent。

这解释了两个常见现象。第一，日志里的 `[accepted]` 只说明握手成功。第二，页面渲染期间服务端还可以接收该页面发来的 `PATCH` 或 `PUT /scene/state`。这次 HTTP 保存和 WebSocket 回执是两个请求。

<a id="agent"></a>

## 4. Agent 怎样决定下一步

`Agent` 在进程内共用模型客户端、存储对象和默认工具注册表。每条消息的 `messages`、`trace`、`steps`、`WorldInspector`、修正次数和浏览器回调都在 [`_run_turn()`](../src/my_agent/agent.py#L224) 本次调用内创建。这样用户之间不会共用某次请求的浏览器连接或调试轨迹。

<a id="context"></a>

### 4.1 哪些信息会给模型

按构建消息的顺序看代码，比直接读所有提示词更容易理解。

| 顺序 | 代码 | 输入给模型的内容 |
| --- | --- | --- |
| 1 | [`build_system_prompt()`](../src/my_agent/agent.py#L126) | 固定规则、当前用户的助手设定和按时区生成的当前时间 |
| 2 | [`get_recent_messages()`](../src/my_agent/memory/short_term.py) | 最近若干轮已完成对话，按从旧到新的顺序展开 |
| 3 | [调度上下文](../src/my_agent/scheduler/engine.py) | 有浏览器连接时带上当前环境、生活意图、已安排的计划与事件 |
| 4 | [`scene_context()`](../src/my_agent/scene.py#L330) | 仅场景请求添加。带预检索到的记忆、世界摘要、当前地点、返回路线和可用视口 |
| 5 | `message` 或 [`OPENING`](../src/my_agent/scene.py#L353) | 本次用户原话。省略消息表示进入页面，使用开场指令 |
| 6 | `assistant.tool_calls` 和对应的 `tool` 消息 | 本轮已执行的工具请求与结果，供下一次模型调用参考 |

`messages[0]` 先留一个系统消息占位，每次调用模型前再填。这样如果第一步更新了助手称呼，第二次请求就能读到新称呼。`Turn.start` 记录本次用户消息的位置，供无工具 JSON 兜底使用。`Turn.messages` 保留本轮推理需要的完整消息，`Turn.history` 从本次用户消息开始，只收集将来可以回放的调用与回执。

**提示词的分工**

| 提示词 | 生效条件 | 主要内容 |
| --- | --- | --- |
| [`SYSTEM_PROMPT`](../src/my_agent/agent.py#L37) | 所有对话 | 固定规则、记忆检索和更正、助手设定、如何提取新事实 |
| [`SCENE_PROMPT`](../src/my_agent/scene.py#L288) | 带 `SceneRequest` | 页面创作、人物构图、动作呈现、视口、加载与性能要求 |
| [`RUNTIME_PROMPT`](../src/my_agent/world.py#L203) | 有浏览器回调 | 解释 `window.scene`、事件、节点标记、对象和动作注册 |
| [`CONTINUE_PROMPT`](../src/my_agent/world.py#L240) | 已有世界且正在对话 | 在原地修改、观察、跨场景移动、恢复已有动作及持久化规则 |
| [`FINAL_PROMPT`](../src/my_agent/agent.py#L31) | 要求模型结束查询、提交最终回答 | 根据已有证据作答，不再请求其他工具 |

助手的称呼、风格和时间在 `build_system_prompt()` 内动态拼接。页面源码和用户设定各自有明确用途。能调用什么工具仍由当前请求提供的工具列表和 Python 校验决定。

### 4.2 一轮对话可能请求模型多次

`_run_turn()` 在一轮对话前后通知调度器，正式的模型循环在 `_iterate()`。有浏览器时，模型还会收到环境与计划的只读摘要。成功交付并确认版本后才应用 `planning`。自主模型调用独立使用 [reflect()](../src/my_agent/scheduler/model.py)，不进入下述循环。

这里把用户发一次消息称为「一轮对话」。每次进入 `for iteration in range(limit)` 才消耗一次模型调用额度。一个模型响应还可能包含多个工具调用。

| 阶段 | 关键变量和函数 | 发生什么 |
| --- | --- | --- |
| 准备 | [`Turn`](../src/my_agent/turn.py)、`scene_tools()` | 判断是否开场，是否有正在运行的世界，为本次请求构造工具说明 |
| 调用 | [`_call_llm()`](../src/my_agent/agent.py#L403) | 根据当前阶段传入工具。普通阶段用 `required`，只剩回答工具时明确指定 `respond_to_user` |
| 检查 | [`Turn._parse()`](../src/my_agent/turn.py) | 先核对整批工具名、解析所有 JSON 参数，再依次调用处理器。各工具的业务规则仍由各自的处理器检查 |
| 获取结果 | `Turn.accept()`、`ToolResult.final` | 有尚未结束的工具时，把查询或操作结果交给下一次模型请求。模型同时给出过早的回答时，要求它看完结果再回答 |
| 交付 | `SceneDelivery.submit()`、[`apply_scene()`](../src/my_agent/scene.py#L92) | 浏览器模式需要等执行回执。可修复的技术错误在原有额度内最多修正一次。意图矛盾、返回失败或核验失败直接结束 |
| 存储 | `Turn.history`、`Agent._remember()` | 非开场对话移除临时页面检查和失败尝试，保留最终回答与有效工具记录，再处理新增事实 |

**一轮只采用一个最终回答。** 同一批有多条合法的 `respond_to_user` 时，只保留最后一条用于执行、历史、记忆和计划。整批预检仍在执行任何工具前进行。调试轨迹保留原始模型输出，方便追溯。这个选择不需要额外请求模型。

[DebugRun](../src/my_agent/debug_log.py) 为每轮单独收集 `trace`。模型调用前冻结请求消息，调用后记录模型输出、工具参数、耗时和可用的 token 统计。沉浸场景还记录预检索、页面读取、浏览器回执和重试结果。开场、未完成或报错的尝试也会留下调试记录。自主活动在成功领取任务后记录触发原因、实际调用和确认结果，空轮询不写日志。场景接口只返回交付结果。要检查浏览器本地脚本异常，还需查看浏览器控制台。

### 4.3 模型不停查询，或者调用了不存在的工具，会发生什么

以连续调用 `inspect_world` 为例，默认上限是 6 次模型请求。一次可能的最坏路径是三次检查、一次指定回答、一次无工具 JSON 回答、一次页面修正。简单对话可能第一次就结束。

- [`WorldInspector`](../src/my_agent/world.py#L93) 在每轮对话内累计实际读取次数，最多 3 次。并列查询也逐项计数。重复读取相同的 `kind + target + offset` 会被拦截，读取整个世界时忽略 `target`。
- `previous_batch` 检查相邻两次是否返回同一组非回答工具与参数。`turn.reason` 记录为什么要求直接回答。最后一个调用名额也会进入这个阶段。
- 如果模型把 `scene` 当作工具名，场景请求会丢弃这批无效调用，并指定 `respond_to_user`。已经完成的前一批有效查询仍在上下文里。普通聊天对未注册工具保留了抛异常的行为。
- 如果指定回答后仍然给出不合规的调用，场景模式在还有额度时可切换一次 [`_finish_scene_json()`](../src/my_agent/agent.py#L347)。这次不提供工具，以 JSON 方式获取回答，再走相同的场景校验和交付逻辑。
- 若一直没有合法回答，返回 `incomplete: true`。外壳保留现有画面、恢复可重试的输入，服务端跳过此次对话保存。

**整批预检查的边界。** 如果本批有未注册工具，排在它前面的写入也不会执行。一旦处理器已经实际写入助手设定或更正记忆，后续页面失败不会撤销这些写入。这里没有跨 PostgreSQL、Qdrant 和浏览器的统一事务。

<a id="tools"></a>

## 5. 工具如何注册，又如何变成 Python 调用

[tools/base.py](../src/my_agent/tools/base.py) 定义了三个很小的对象。阅读具体工具前先看它们。

| 名称 | 保存什么 | 谁使用 |
| --- | --- | --- |
| `Tool` | 名字、用途、JSON 参数结构、Python 的 `handler` 和中间结果回放策略 | `to_openai_schema()` 把调用说明交给模型，实际代码留在 Python |
| `ToolContext` | 当前 `user_id` 和本次 `trace` | 处理器从这里获取身份，检索工具无需让模型再选用户 |
| `ToolResult` | 回传内容 `content`、结束标志 `final`、供程序使用的 `data` | Agent 根据 `final` 决定继续查询还是提交回答 |

[`build_default_registry()`](../src/my_agent/tools/__init__.py) 组装默认工具。[`ToolRegistry`](../src/my_agent/tools/registry.py) 拒绝同名注册、按名称查找实现、生成模型看到的说明。`Agent.register_tool()` 可为当前 Agent 实例增加工具。

| 工具名 | 处理哪类需求 | 实现位置 |
| --- | --- | --- |
| `workspace` | 按成员权限查看工作区结构、发布应用和调用操作 | [workspace/tool.py](../src/my_agent/workspace/tool.py) |
| `schedule` | 用户主动委托的站内提醒，支持查询、创建、修改、暂停、恢复、取消 | [scheduler/model.py](../src/my_agent/scheduler/model.py) |
| `search_memory` | 根据一组查询取回事实，返回记忆 ID 和相似度等信息 | [tools/memory.py](../src/my_agent/tools/memory.py#L77) |
| `correct_memory` | 指定被更正的记忆和新事实，保留旧记录 | [tools/memory.py](../src/my_agent/tools/memory.py#L94) |
| `respond_to_user` | 给出最终回答和可选的新增事实。场景模式再附带 `scene` | [tools/memory.py](../src/my_agent/tools/memory.py#L112) |
| `update_assistant_profile` | 整段替换长期称呼、语气等助手设定 | [tools/assistant_profile.py](../src/my_agent/tools/assistant_profile.py#L52) |
| `list_assistant_profile_versions` | 查询设定的历史版本 | [tools/assistant_profile.py](../src/my_agent/tools/assistant_profile.py#L116) |
| `rollback_assistant_profile` | 将某个历史版本恢复为当前设定 | [tools/assistant_profile.py](../src/my_agent/tools/assistant_profile.py#L154) |
| `inspect_world` | 临时读取本次连接的画面信息 | [world.py](../src/my_agent/world.py#L149)，仅有活跃世界的浏览器对话可用 |

[`scene_tools()`](../src/my_agent/scene.py#L232) 在每个场景请求里单独调整工具说明。开场只提供回答工具，要求完整 HTML，去掉 `memory_save`。正在对话时按条件允许局部修改或返回地点。这个处理不会将某个用户的浏览器挂到全局工具表中。

假设模型给灯加了一个名为 `dimLamp` 的动作。它属于 iframe 内的 `actions` 表，后续由 `{"op":"call","name":"dimLamp","args":{"level":0.6}}` 触发。Python 不需要为这个动作新增一个 `Tool`。遇到「未注册的工具」去查 `available`，遇到「未注册动作」去查 iframe 的 `registerAction()` 和当前地点。

<a id="memory"></a>

## 6. 对话、长期记忆和助手设定

<a id="storage"></a>

### 6.1 先判断一条信息属于哪里

| 用户说的或做的事 | 保存位置 | 下次怎样用 |
| --- | --- | --- |
| 「你刚才说了什么？」 | PostgreSQL `chat_turns` | 按轮次和时间顺序回放近期消息 |
| 「我看书喜欢暖光。」 | 模型选择存入 `memory_save` 后，去重写入 Qdrant | 用语义相近的查询检索 |
| 「以后叫我小宇，说话简洁一点。」 | PostgreSQL `assistant_profile_versions` | 每次请求读取最新版本，加入系统提示 |
| 「把书房的灯调成暖色。」 | PostgreSQL `scene_documents` 内当前地点的 `changes` | 重建书房时重新应用样式 |
| 用户在标记过的输入框里打了半句 | 当前标签页 `sessionStorage` 中的 `fields` | 同一地点、同一字段重新出现时回填 |
| 页面里某个定时器的进度或闭包变量 | 正在运行的 iframe | 同一个实例可以继续使用，刷新后需要由页面专门重建 |

同一句话可以落在多个位置。例如调灯和阅读偏好分别出现在 `changes`、Qdrant 和本轮聊天记录。清空其中一处不会自动清除另外两处。

### 6.2 PostgreSQL 保存了什么

[核心表](../scripts/core.sql)统一放在 `core` Schema。连接管理见 [database.py](../src/my_agent/database.py)，初始化、备份和详情保留策略见[数据库说明](postgresql.md)。

| 表 | 关键列 | 读写规律 |
| --- | --- | --- |
| `chat_turns` | `id, user_id, messages, created_at` | [ShortTermMemory](../src/my_agent/memory/short_term.py) 每次将整轮消息序列存为一条 JSON 记录。先按 ID 倒序取最近 N 条，再反转、展开供模型使用 |
| `turn_memory_stats` | `turn_id, written, skipped` | 记忆存储确认后记录新增和去重数量 |
| `debug_runs` | `id, user_id, source, status, turn_id, trace` | [DebugLog](../src/my_agent/debug_log.py) 保存独立的执行摘要与压缩 JSON 轨迹。开场、自主活动等可以没有 `turn_id`。旧对话沿用已有索引，启动时不再扫描历史。调试记录不会回放给模型 |
| `assistant_profile_versions` | `id, user_id, content, reason, created_at` | [AssistantProfileStore](../src/my_agent/memory/assistant_profile.py) 追加版本，同一用户 ID 最大的记录生效 |
| `scene_archives` | `user_id, revision, pages` | [SceneArchive](../src/my_agent/scene_archive.py) 每位用户一行，保存最新路线、台词和描述。`revision` 用于防止旧版本覆盖新版本 |
| `scene_documents` | `user_id, place, data` | 每个地点单独保存 `scene` 和 `changes` |
| `agendas` | `user_id, due, data` | [调度器](scheduling.md)保存计划、生活状态、预算和最后观测时间，按最近的用户提醒时间建索引 |
| `deliveries` | `id, user_id, due, kind, text, seen` | 待确认的站内提醒和主动消息，按用户隔离 |

`SHORT_TERM_LIMIT` 只影响读多少条记录，代码没有按这个数量删除旧行。`chat_turns.messages` 包含角色、工具调用和工具结果，行数不能直接当成聊天气泡数。浏览器模式还会过滤检查产生的临时信息，正常的最终回答记录不附带整页 HTML。

### 6.3 一条事实从写入到召回

**生成向量。** [embedder.py](../src/my_agent/memory/embedder.py) 运行本地 FastEmbed。`embed_passages()` 对事实文本编码，`embed_query()` 先在查询前加中文检索指令再编码。向量可以用来寻找意思接近的文本。时间、用户 ID 和召回次数等信息放在 Qdrant 的附加字段中。

**保存。** `respond_to_user` 处理器将候选事实放进 `result.data["memory_save"]`。真正写库发生在 `_save_facts()`。它先批量生成向量，再按顺序做两次比较。

1. 同批比较。新向量与本批已保留向量的余弦相似度达到 `DEDUP_THRESHOLD` 时跳过。
2. 已有库比较。在当前用户的有效记忆中取最相似的一条，分数达到同一阈值时跳过。
3. 其余事实分配 UUID，构建 `PointStruct`，批量 `upsert`。调试轨迹中的 `save.written` 和 `save.skipped` 可以帮助判断哪一步生效。

**回放。** `chat_turns` 保存当时的回答和记忆候选，`turn_memory_stats` 记录该批事实成功处理后的新增与去重数量。回放通过左连接核对回执，未确认的批次会从发给模型的参数中移除 `memory_save`，原始对话仍可在调试台核对。旧版记录也适用，不改写数据库。后续请求仍可从 Qdrant 检索到实际存在的事实。

**检索。** [`MemoryStore.search()`](../src/my_agent/memory/store.py#L83) 使用余弦距离集合，要求 `user_id` 匹配，默认排除 `status=superseded`。这里有两条不同的调用路径。

| 路径 | 触发时机 | 结果与附加动作 |
| --- | --- | --- |
| 预检索 | 生成场景回答前或领取返回决策后 | 直接调用 `store.search()`，将本次命中的原始信息交给模型，省去模型先发起检索的一次往返 |
| [`search_memory`](../src/my_agent/tools/memory.py#L134) | 模型决定进一步查询，普通聊天也可用 | 遍历 `queries`，返回 ID、文本、分数和状态等，汇总去重后的命中 ID，再调用 `touch_recall()` |

两条路径共用 `hit_view()`。每条结果包含 ID、未舍入的召回分数和原有载荷，包括正文、写入时间、优先级、召回记录和更正关系。调试台可展开「完整召回信息」。模型看到的历史用户消息附带该轮写入时间，原始记录保持不变。记忆没有推算的有效期，模型结合时间、上下文和相似度判断其适用性。

`reCallCounter` 和 `latestRecallAt` 统计的是显式检索工具的命中情况。预检索和保存前的去重查询不会增加这两个值。`priority` 当前会被存储和返回，`search()` 没有按它另做一次排序。

**更换嵌入模型时要留意已有数据。** [MemoryStore 初始化](../src/my_agent/memory/store.py#L45) 仅在集合不存在时创建集合。改动 `EMBED_MODEL` 或 `EMBED_DIM` 不会自动把已有事实重新编码。使用新模型前应检查集合维度和已有向量来源。

### 6.4 更正记忆与回滚设定有什么区别

用户说「以前我爱暖光，现在更喜欢中性光」，模型可以先查到旧记忆 ID，再调用 [`correct_memory`](../src/my_agent/tools/memory.py#L192)。处理器会检查归属、存在性、是否已经被更正。单条内容完全相同时返回 `unchanged`。

有变化时先写新事实。新记录的 `supersedes` 指向旧 ID，`priority` 为旧记录最大值加一。接着 [`mark_superseded()`](../src/my_agent/memory/store.py#L132) 给旧记录设置 `status`、`superseded_by` 和时间。查历史时可显式使用 `include_superseded: true`。两次写入分开执行，排查中途失败时要检查新旧两边。

用户说「把你的说话风格恢复到之前那版」，则走 [助手设定工具](../src/my_agent/tools/assistant_profile.py)。更新时传入完整设定文本，空串表示清空，内容相同直接返回。列版本默认取 10 条，上限 20 条。回滚到旧版本会复制其内容并追加一条新记录，原版本仍然可查。

<a id="browser"></a>

## 7. 模型生成的页面如何在浏览器里工作

### 7.1 外壳和沙箱各自管什么

| 文件 | 关键入口 | 职责 |
| --- | --- | --- |
| [scene.html](../src/my_agent/static/scene.html) 和 [scene.css](../src/my_agent/static/scene/scene.css) | `#stage`、`#arrival`、`#composer` | 容纳生成页面、开场加载动画、输入框、语音按钮、返回菜单和文字视图 |
| [scene.js](../src/my_agent/static/scene/scene.js) | `requestScene`、`runTurn`、`execute` | 读取身份，管理待处理请求、消息连接、交付、页面切换、重试 |
| [places.js](../src/my_agent/static/scene/places.js) | `createPlaces`、`persistentEdits` | 维护地点列表，筛选可恢复修改，同步 PostgreSQL 与本标签页 |
| [frame.js](../src/my_agent/static/scene/frame.js) | `preparePage`、`handshake`、`request` | 创建 iframe，装入运行时代码，管理端口、超时、暂停和销毁 |
| [runtime.js](../src/my_agent/static/scene/runtime.js) | `installRuntime`、`snapshot`、`apply` | 在沙箱里提供 `window.scene`，检查画面、执行操作、回滚失败修改 |
| [geometry.js](../src/my_agent/static/scene/geometry.js) | `bounds`、`fit`、`place`、`constrain` | 计算可视区域，约束主体大小、位置和动画轨迹 |
| [renderer.js](../src/my_agent/static/scene/renderer.js) | `addLayer`、`tick`、`cover` | 为运行时管理的 Canvas 图层共用绘制时钟，控制开销 |
| [observation.js](../src/my_agent/static/scene/observation.js) | `observeDrawing`、`pixels`、`read` | 采集近期真实指针轨迹和画布像素摘要 |
| [operations.js](../src/my_agent/static/scene/operations.js) | `invoke` | 由宿主补充应用绑定和请求 ID，处理写入确认 |
| [workspace.js](../src/my_agent/static/scene/workspace.js) | `installWorkspace`、`scan`、`capture` | 发现、恢复、更新显式标记的本地字段 |

`scene.js` 里的 `world` 指向外壳正在使用的页面实例，持有 iframe、通信端口的操作方法和版本。`world.py` 中的 `WorldSnapshot` 是一次请求上传的有限信息。`window.scene` 则是生成脚本在 iframe 内能调用的 API。

### 7.2 整页生成、原地修改、返回地点

[`scene_tools()`](../src/my_agent/scene.py#L232) 先决定模型可以选什么。[`apply_scene()`](../src/my_agent/scene.py#L92) 再检查实际收到的内容。[`execute()`](../src/my_agent/static/scene/scene.js#L187) 最后完成浏览器端分发。

| `scene` 的内容 | 使用场景 | 浏览器实际操作 |
| --- | --- | --- |
| `{"html":"<main data-answer></main>"}` | 开场 | 准备新沙箱，候选页就绪后切换 |
| `{"intent":"talk","ops":[]}` | 只说一句话 | 更新台词，保留已有页面和运行中的组件 |
| `{"intent":"act","ops":[...]}` | 改样式、加组件、表情或动作 | 在当前 iframe 内按顺序操作，可附带 `expected` |
| `{"intent":"enter","html":"..."}` | 新地点或明确要求重绘 | 准备新沙箱，保留来路 |
| `{"intent":"return","return_to":"study"}` | 返回历史中 ID 为 `study` 的地点 | 优先恢复暂停的页面，否则按原文档和持久修改重建 |

模型在原有回答里选择意图。服务端核对操作与意图是否匹配，模型省略声明时可从唯一的操作字段推断意图。历史地点只允许使用本轮目录中的 ID。「我回来了」「不要回去」等句子不会直接触发跳转。参见[返回相关测试](../tests/test_world.py#L717)。

`intent` 只用于服务端校验。浏览器按实际操作核对当前地点、执行步数与[可选结果检查](../src/my_agent/static/scene/verification.js)。`expected` 最多六项，可检查存在、可见、移除、属性值或变化。检查随动作一并执行，不写入场景存档，也不增加模型调用。参见[完整协议](scene-runtime.md#意图与回执)。这能确认模型提交的操作是否完成，仍可能遇到模型误解用户意图的情况。

### 7.3 生成的脚本为何可以调用 `scene`

[`preparePage()`](../src/my_agent/static/scene/frame.js#L15) 创建 `sandbox="allow-scripts"` 的 iframe，把运行时函数、几何和画布辅助函数、回答和恢复数据写到 `srcdoc` 中，最后接上模型生成的 HTML。`installRuntime()` 提前在 iframe 的 `window` 上暴露 API，所以后面的生成脚本可以直接注册对象和行为。

场景内通过 `MessageChannel` 和外层通信。`handshake()` 核对来源窗口和端口。沙箱没有 `allow-same-origin`，策略限制外部连接，图片和媒体使用内嵌的 `data:` 或 `blob:` 地址。宿主控制输入框，生成页面可用 `scene.draft()` 填草稿，发送仍由用户确认。

这套隔离也有边界。生成脚本能在自己的页面内运行，阻塞主线程的同步循环可能令页面卡住。资源检查和异步超时无法强行打断所有同步代码。

### 7.4 模型能看见多少页面

[`snapshot()`](../src/my_agent/static/scene/runtime.js#L300) 汇总可用空间、最近问题、绘图区、可调用动作、`scene.state`、对象、画面文字和事件名。总长度最多 6,000 字符，单项也会截断。摘要在发送消息时取得，平时没有持续把屏幕传给模型。

[`inspect()`](../src/my_agent/static/scene/runtime.js#L338) 提供四种进一步检查。单次返回从 `offset` 开始最多 5,000 个字符，并附带总长度。服务端再加上 `remaining_inspections`。

| `kind` | 能读到什么 |
| --- | --- |
| `object` | 注册名、元素 ID 或选择器对应的对象。DOM 元素含位置、变换、裁切信息和外部 HTML |
| `action` | 当前已注册动作的函数源码 |
| `world` | `document.body.innerHTML` 的一段 |
| `drawing` | 指定绘图区或最近操作过的绘图区摘要 |

以鼠标画笑脸为例，[observation.js](../src/my_agent/static/scene/observation.js) 会记录用户在 Canvas 或 `data-drawing` 区域的指针动作。对可读取的 Canvas，它将像素缩到 40 × 20，比较边缘底色，用 `#` 和 `.` 表示对比，再附上最近最多 7 笔、每笔最多 10 个归一化坐标点。画布清空后会清掉对应旧笔迹。细线、复杂颜色、遮挡或没有暴露的 Canvas 内部对象都有可能无法辨识。

### 7.5 七种局部操作

[`Operation` 和 `ActionPlan`](../src/my_agent/world.py#L33) 定义传输结构。一次计划最多 20 个操作。[`run()`](../src/my_agent/static/scene/runtime.js#L424) 按类型分发，具体参数还会在浏览器执行时检查。

| `op` | 实现和常见用途 |
| --- | --- |
| `create` | 向父节点追加一个无脚本的根元素，默认父节点为 `body`，可用 `name` 注册 |
| `update` | 修改现有元素的 `text`、`style` 或 `attrs`。改 `text` 会替换该节点的子内容 |
| `replace` | 用新的单根元素替换现有节点，必要时沿用原来的 ID 和对象引用 |
| `remove` | 从 DOM 移除目标。整页结构受额外限制 |
| `animate` | 使用关键帧和持续时间做临时动画。要保留最终位置，可另提交 `update` |
| `define` | 把 `code` 编译为动作函数体。默认立即运行并注册，`run:false` 仅安装，`retain:false` 跳过动作注册 |
| `call` | 通过 `name` 调用已注册动作，并将 `args` 传入该动作 |

`define` 的函数体可使用 `args`、`fx` 和 `scene`。例如，用户希望下次一句话就能把台灯变暗，可以让模型安装这个动作。下例只安装，不改变当前亮度。

```json
{
  "intent": "act",
  "ops": [
    {
      "op": "define",
      "name": "dimLamp",
      "run": false,
      "description": "用 args.level 设置台灯亮度，范围 0 到 1",
      "code": "const lamp = scene.getObject('lamp'); lamp.style.opacity = String(Math.max(0, Math.min(1, args.level)));"
    }
  ]
}
```

之后通过 `{"intent":"act","ops":[{"op":"call","name":"dimLamp","args":{"level":0.6},"persist":true}]}` 调用。这里的 `persist:true` 让亮度修改也参与重建。若仅需修改一次亮度，直接用 `update` 更简单。这个例子是协议示意，仓库没有预置台灯功能。

### 7.6 页面怎样互动、控制开销和处理失败

- **说话与主动反应。** `present()` 更新 `[data-answer]` 并触发 `reply`。外层还会发送 `typing`、`thinking` 等事件。可见、没有待处理请求且输入为空时，约 40 秒空闲会触发 `idle`。具体反应由生成页面的监听器决定，这个定时器本身不会请求模型。语音输入用浏览器的中文语音识别能力，结果填入草稿。
- **位置。** `bounds()` 扣掉输入区域，也考虑祖先节点裁剪。`place()` 用相对位置放置对象。`fit()` 和 `constrain()` 尝试让主体及运动轨迹留在可见范围。自定义脚本可以绕过这些辅助函数，越界时要同时检查 HTML、CSS 和实际使用的动画方式。
- **绘制。** `validate()` 检查节点数与标记为 `data-require-content` 的画布。页面节点上限 800，运行中的无限动画超过 24 个会暂停超出的部分。`renderer.js` 最多托管两个全屏图层，目标约 30 帧每秒，负载高时可降到约 15 帧。自定义的独立绘制循环不归这个时钟管理。
- **临时效果。** `createEffects()` 管理 `fx.animate`、`fx.wait`、`fx.later`、`fx.layer`、`fx.listen` 等。在准备下一条消息的摘要或暂停当前地点时，临时效果会被清理。长期按钮要用页面自己的监听器，重建时再安装。
- **失败回滚。** [`checkpoint()`](../src/my_agent/static/scene/runtime.js#L453) 记录 DOM 增删、属性和文本修改、注册表和可复制的状态。`transact()` 统一管理聊天动作和自主活动的超时、中断和回滚，`protectScene()` 保护已有地标和页面主体。自主活动还需保留输入框、回答和持久字段。动作失败后 `apply()` 尝试恢复原状，回传 `completed`、`rolledBack` 和最新摘要。恢复提示跳过页面的 `reply` 回调，避免重现错误。观察器只记录有限次修改，画布像素、外部计时器和闭包无法保证回滚。

<a id="archive"></a>

## 8. 刷新、重启和返回旧场景

### 8.1 先看页面启动时的分支

[scene.js 的初始化代码](../src/my_agent/static/scene/scene.js#L383) 读取 URL 的 `user_id`。没有 ID 时，底部输入框用于选择身份。有 ID 时调用 `requestScene(undefined, true)`，第二个参数表示优先尝试恢复。

```text
打开沉浸页面
  ├─ 没有 user_id → 显示身份输入
  └─ 有 user_id → 读取标签页副本，再请求 GET /scene/state
       ├─ 已有可用地点 → restorePage → showPage → preparePage
       │    ├─ 原文档初始化 → 恢复 changes → 恢复本地 fields → 继续使用
       │    ├─ 修改恢复失败 → 丢弃候选沙箱，尝试原文档并提示
       │    └─ 原文档也打不开 → 保留记录，提供重新开场入口
       ├─ 确认没有存档 → 建立 WebSocket，请模型生成开场
       └─ 服务暂不可用 → 尝试本地副本，无副本时提示重试
```

首次生成开场时，Agent 可以读取历史、用户设定和相关记忆，跳过新增聊天与长期事实的步骤。浏览器仍会为成功显示的新页面建立场景存档。已有存档正常恢复时，浏览器不会发送 `/scene/ws` 开场请求。

用户长时间离开后回来，由 [agenda.js](../src/my_agent/static/scene/agenda.js) 通过 `/scene/events` 恢复前台同步。调度器按用户判断 `presence.returned`，优先复用已有计划。需要模型决定时走一次 `reflect()`，与其他自主决策共享额度。详见[返回互动](scheduling.md#return)。

### 8.2 一条存档长什么样

[`SceneSave`、`ScenePatch` 和 `SavedPlace`](../src/my_agent/scene_archive.py#L53) 校验浏览器提交的数据。下面接着使用书房示例。提交时携带客户端最后读取的版本，服务端成功写入才将版本加一。

```json
{
  "revision": 4,
  "pages": [
    {
      "id": "study",
      "title": "书房",
      "objects": "desk, lamp",
      "appearance": "短发，浅色外套",
      "scene": {
        "html": "<body data-place='书房' data-appearance='短发，浅色外套'><main id='desk'><div id='lamp'>台灯</div><p data-answer></p></main></body>"
      },
      "answer": "灯光调暖了。以后你看书，我就记得用这个色调。",
      "changes": [
        {"op": "update", "target": "lamp", "style": {"backgroundColor": "#ffd49a"}}
      ],
      "full": false
    }
  ]
}
```

`scene.html` 是进入书房时的文档，`changes` 是后来确认过的持久修改。只打开 `scene.html` 看不到后来调暖的灯。恢复时必须在原页面注册好节点和动作后按顺序执行 `changes`。[runtime.js 的初始化段](../src/my_agent/static/scene/runtime.js#L738) 实现了这个顺序。

### 8.3 哪些操作在刷新后保留

[`persistentEdits()`](../src/my_agent/static/scene/places.js#L2) 在外层筛选成功操作。[`PlaceUpdate.check_changes()`](../src/my_agent/scene_archive.py#L29) 在服务端再次检查。修改规则时要一起读。

| 原操作 | 刷新时的默认行为 | 想改变默认行为时 |
| --- | --- | --- |
| `create`、`update`、`replace`、`remove` | 依次重建结构、文字、属性与样式 | 临时道具或样式设 `persist:false` |
| `animate` | 始终跳过 | 要留下结果，再用 `update` 设置最终样式 |
| `define` | 默认只保存可复用的定义，恢复时改为 `run:false` 并去掉参数。若同时设了 `retain:false` 且未指定 `persist`，整条跳过 | 需要该函数创建组件、绑定事件或绘制内容时设 `persist:true`，并允许 `run` |
| `call` | 默认跳过 | 确实要重新执行才设 `persist:true` |
| `scene.state`、手绘像素、任意 JS 变量 | 不自动序列化 | 根据可保存的数据和初始化代码重建所需部分 |
| 带 `data-persist` 的文本字段 | 同一标签页、用户和地点内恢复 | 给字段稳定的键名。关闭标签页后不应依赖该草稿继续存在 |

`define` 最易混淆的三个参数分别控制不同时间点。

- `run` 控制收到这条定义时是否立即执行。
- `retain` 控制执行后是否把函数注册为当前世界里可再次调用的动作。
- `persist` 控制恢复时如何处理这条操作。明确指定 `false` 时连定义也不会写入修改记录。

假设通过对话让页面新增一个按钮，可以分两步安装结构和行为。下面是模型可以提交的 `scene` 对象。

```json
{
  "intent": "act",
  "ops": [
    {
      "op": "create",
      "html": "<button id='counter' type='button'>0</button>"
    },
    {
      "op": "define",
      "name": "installCounter",
      "persist": true,
      "retain": false,
      "code": "const el = document.getElementById('counter'); el.onclick = () => { el.textContent = String(Number(el.textContent) + 1); };"
    }
  ]
}
```

刷新时先出现按钮，再安装监听器，按钮仍然可点。点击次数会从 0 开始，因为计数值没有被单独保存。排查某个工具刷新后失效，可以按**结构是否存在、行为是否安装、数据是否保存**三步确认。这也适用于画板、便签和其他由模型临时创建的组件。

### 8.4 本地副本、服务端存档和写入冲突

[`createPlaces()`](../src/my_agent/static/scene/places.js#L19) 维护当前用户的路线，`pages.at(-1)` 是当前地点。`sessionStorage` 的键为 `scene:places:v3:<user_id>`。

1. **读档。** `load()` 比较服务端与本地版本。存在尚未同步的本地修改且两端基准版本相同时，保留本地修改。通常使用服务端版本，并按地点 ID 合并本标签页的草稿。服务端没有存档时，版本为 0 且标记为 `dirty` 的本地页面可在恢复后提交。
2. **本地保存。** `arrive()`、`resume()` 和 `update()` 记录路线或已确认操作并标记 `dirty`。`saveFields()` 单独更新标签页内的草稿。
3. **同步。** `commit()` 串行提交。开场、切换地点和存在未同步修改时用 `PUT` 提交完整路线。已有确认基线时，原地操作用 `PATCH` 提交当前地点描述、最新回答、容量标记和本次新增的 `changes`。纯聊天的 `changes` 为空，无需读取或重写已分离的文档。服务端在同一事务中核对用户、版本和增量目标，成功后版本加一。
4. **冲突。** 两个标签页都读取版本 4 时，第一个写入成功后，第二个再提交 4 会收到 `409`。页面提示有更新，系统不自动合并两套修改。刷新时优先采用较新的服务端版本，未同步的本地改动可能丢失。

**画面和数据库各有一次确认。** 脚本执行成功后，`commit()` 若遇到超时或冲突会提示用户。画面已更新时，回执会同时带有 `ok:true` 和 `persisted:false`，本轮不向调度器交接计划。排查「这次看起来对，刷新又变了」时，要另外核对 `PATCH` 或 `PUT /scene/state` 和随后的 `GET /scene/state`。

**草稿的范围。** [workspace.js](../src/my_agent/static/scene/workspace.js) 读取 `data-persist` 的值，未提供名字时使用元素 ID。它会跳过名字或提示中带有密码、密钥等标记的字段。初始化时回填草稿，用户输入、点击或页面操作成功后重新采集。每项最多 65,536 个字符，整份序列化结果最多 131,072 个字符。`fields` 不随场景存档提交。页面本身若把内容显示成普通文字、写进 `scene.state` 或放入可检查的 DOM，仍有可能被摘要或查询读取。不要把敏感内容放入生成页面。

### 8.5 返回旧地点和重新开场

| 用户操作 | 对应代码 | 结果 |
| --- | --- | --- |
| 去海边 | `showPage()`、`places.arrive()` | 创建新页面，按顺序加入路线，将最近一个旧实例暂停并隐藏 |
| 说「回来吧」 | `apply_scene()`、`goBack()` | 模型选中历史地点后按 ID 返回，服务端核对 `restored` 和 `active` |
| 菜单里返回或回到开场 | `requestScene(..., returning)` | 浏览器直接使用本地路线。存档更新与清理已移除地点的自主计划共用一次事务，无需请求模型 |
| 刷新或重启后重新打开 | `places.load()`、`restorePage()` | 读取当前地点，在新沙箱中重建 |
| 选择「重新开场」 | `requestScene()`、`arrive(..., opening)` | 成功创建新开场后重置路线。原有聊天、设定和长期记忆仍在 |

浏览器最多保留一个先前的暂停实例。直接唤醒时，内存里的按钮监听器和画布有机会完整保留。实例失效、标记的关键物件丢失或返回更早地点时，需要从存档新建沙箱。路线最多六处，包括开场和最近五处。返回会裁掉目标之后的路线。

### 8.6 看到 ID 和版本号时，先分清用途

| 字段 | 有效范围 | 用途 |
| --- | --- | --- |
| `user_id` | 用户分区 | 选择历史、设定、用户事实和场景存档 |
| `pages[].id` / `world.current.id` | 一个地点 | 返回指定地点，匹配该地点的本地草稿 |
| `world.version` | 当前 iframe 实例 | 拒绝对旧画面执行的延迟命令。重建或恢复实例时更新 |
| WebSocket 消息的 `id` | 一次检查或执行请求 | 将浏览器回执匹配到正确命令 |
| `tool_call_id` | 一次模型工具调用 | 把工具结果匹配到对应的模型请求 |
| `revision` | 当前用户的整份场景存档 | 防止旧标签页覆盖新存档 |
| `assistant_profile_versions.id` | 一条助手设定记录 | 查询或回滚某版设定 |

<a id="debug"></a>

## 9. 按症状排查

### 9.1 一条最短的调试路径

1. 在浏览器开发者工具的「网络」面板开启保留日志。用单独的测试账号进入 `/scene?user_id=guide-demo`，避免修改日常使用的账号。
2. 先看 `GET /scene/state`。有存档时核对 `revision`、`pages` 最后一项的 `id`、`answer` 和 `changes`。正常恢复时无需调用模型。
3. 对已有元素提出修改要求，点开 `/scene/ws` 的消息记录。检查请求中有没有当前对象，是否出现 `inspect`，`apply.payload.scene` 选择了什么方式。
4. 找到同一个命令 ID 的回执，看 `ok`、`error`、`active`、`completed`、`verified` 和 `rolledBack`。若收到第二次 `apply`，确认模型是否已经修正。
5. 检查 `PATCH` 或 `PUT /scene/state` 的状态码和新版本。刷新后核对 `GET` 读回的版本和修改，再观察 iframe 里的实际元素。

### 9.2 从现象跳到代码

| 现象 | 第一处检查 | 接着检查 |
| --- | --- | --- |
| 每次打开都重新绘制 | `GET /scene/state` 是否为空，用户 ID 和启动目录是否一致 | `places.load()` 与 `restorePage()` 有没有恢复失败提示 |
| 对话改动刷新后消失 | `changes` 里是否存在目标操作 | `persist`、写入冲突、容量提示，以及恢复时目标元素是否仍存在 |
| 组件还在但按钮点不动 | 监听器是在原 HTML 中绑定，还是通过 `define` 安装 | 恢复时是否执行初始化，是否误用了会清理的 `fx.listen` |
| 点击新增的内容没回来 | 数据只存在 DOM、脚本变量还是 `fields` | 字段是否有稳定键名，是否换了标签页，是否只恢复了组件结构 |
| 助手说回来了，画面没回来 | `world.history` 是否含目标，模型是否提交 `return_to` | `restored` 和 `active` 是否与目标一致，是否误选了 `talk` |
| 助手无法判断画的是什么 | `world.summary` 里是否出现即时像素与笔迹 | `data-drawing`、画布是否被清空、`inspect_world(kind="drawing")` 的结果 |
| 日志里连续出现 `inspect_world` | `WorldInspector.reads` 中的对象临时编号、起点和长度 | 区分读取不同对象、分页和重复读取，再查 `turn.reason` |
| 未注册的工具 `scene` | 模型调用名及 `available` | `scene` 应是 `respond_to_user` 的参数。看下一轮是否已改用指定回答或 JSON |
| 某个动作未注册 | 当前地点摘要中有没有动作名 | 检查动作是否保留、切换地点是否重建、前一次调用是否失败后被移除 |
| 记忆没有写入或检索不到 | 调试台 `save.written`、`save.skipped` 和 `search.hits` | 当前用户、有效状态、去重、Qdrant 集合和嵌入模型是否一致 |
| 更新了助手设定，人物图形没变 | 先分清设定版本和已有场景文档 | 设定影响后续模型请求，现有图形需要页面操作才能改变 |

**核对记忆保存情况。** 在调试台选择用户，展开「查看执行详情」或「核对最近六轮记忆」。`chat_turns` 保存本轮回答中的 `memory_save` 候选。`turn_memory_stats` 在写入完成后记录新增和去重数量。历史对话没有回执时，不能仅凭候选判断当时是否写入。查看时，[memory_status](../src/my_agent/server.py) 调用 [active_texts](../src/my_agent/memory/store.py) 按当前账号和原文核对有效记录，不增加召回计数，不请求模型。原文匹配数与语义去重数可能不同。这里只统计 `memory_save`，更正和助手设定走各自的工具。

### 9.3 失败结果要分开读

| 结果 | 表示什么 | 页面如何处理 |
| --- | --- | --- |
| 调试台显示「后续处理未完成」 | 正常交付后，保存对话、写入记忆、保存回执或更新计划发生异常 | 展开执行详情看 `warning.stage`，各阶段独立记录结果，已执行的动作无需重做 |
| 浏览器应用成功后断线，缺少 `done` | 页面已经更新，服务端的最终结果未知 | 保留当前画面，提示缺少确认，不回填原指令 |
| `done.applied=true` | 浏览器确认交付，纯聊天的空操作也可以成功 | 结束等待，不重复执行 |
| `done.applied=false` 且没有 `incomplete` | 有文字结果，页面操作没有成功 | 尝试在原页面呈现回答，提供恢复入口。已有世界中未确认的操作改为失败说明，跳过本次回答附带的记忆候选 |
| `done.incomplete=true` | 在现有额度内没收到合法最终回答 | 保留原画面，尽量恢复原输入，不覆盖已输入的新草稿，提供重试 |
| WebSocket 关闭码 `1008` | 来源不匹配或请求验证失败等 | 查来源、首条消息和请求结构 |
| WebSocket 关闭码 `1011` | 服务端捕获了未处理异常 | 查看 Python 堆栈。命令 ID 不匹配、回执版本过期和等待超时都值得检查 |
| HTTP `409` / `422` | 分别表示存档版本冲突、提交数据未通过校验 | 核对版本或查看验证错误，不要反复强写旧副本 |

### 9.4 需要查限制值时

| 位置 | 当前限制 | 说明 |
| --- | --- | --- |
| `scene.py` | 用户 ID 128 字符，消息 12,000 字符，整页 HTML 48,000 字符 | 空白消息不能作为开场。未进入历史的当前台词最多补充 1,600 字符 |
| `world.py` | 每份计划最多 20 项，单个动作代码最多 16,000 字符 | `after_ms` 最多 4,000 毫秒，动画 `duration` 最多 8,000 毫秒 |
| `agent.py` | 普通模型输出上限 4,096 tokens，场景 8,192 tokens | 场景模型请求设置 25 秒超时。`parse_scene_reply()` 在输出截断时尝试保住完整回答 |
| `server.py` | 首条 WebSocket 请求等待 10 秒，回执等待 15 秒，线程侧等待 17 秒 | 回执序列化后最多 14,000 字符，必须匹配命令 ID、版本和布尔型 `ok` |
| `frame.js` / `runtime.js` | 候选页准备 6 秒，内部 `apply` 请求 11.5 秒，其他内部请求 2 秒 | 沙箱内操作执行的超时计时器为 9.5 秒 |
| `scene.js` / `places.js` | 外壳一轮等待 60 秒，单次存档读写 3 秒 | 不同环节分别计时，达到外层等待时间也会触发取消 |
| `places.js` / `scene_archive.py` | 每地点最多 256 个持久操作，前端修改记录最多 180,000 个字符 | 超出后提示新修改只在当前实例生效。服务端还限制单个地点序列化长度为 280,000 个字符 |

### 9.5 只读检查存档

在项目根目录执行只读查询，查看版本、地点数和当前地点的修改条数。

```bash
uv run python - <<'PY'
from my_agent.config import settings
from my_agent.database import Database
from my_agent.scene_archive import SceneArchive

db = Database(settings.database_dsn.get_secret_value())
try:
    data = SceneArchive(db).load("guide-demo")
    pages = data["pages"]
    print("版本", data["revision"], "地点数", len(pages))
    if pages:
        print("当前地点的修改条数", len(pages[-1].get("changes", [])))
finally:
    db.pool.close()
PY
```

本项目按用户 ID 选择数据，没有登录鉴权。调试台的 `trace` 可能含完整对话、系统提示、用户记忆、场景代码和页面读取结果。轨迹在 PostgreSQL 中压缩保存，默认持续保留。存档也包含可运行的 HTML 和脚本。请在可信本地环境使用，不要把真实账号的完整调试响应、存档或 `.env` 贴到公共渠道。

<a id="change"></a>

## 10. 以后修改需求时从哪里开始

### 10.1 改动地图

| 想改的内容 | 优先看 | 同时核对 |
| --- | --- | --- |
| 语气、称呼、何时检索记忆 | `agent.py` 的 `SYSTEM_PROMPT`、`build_system_prompt` | `tools/assistant_profile.py` 和 `test_system_prompt.py` |
| 向量检索、去重、记忆更正 | `memory/embedder.py`、`memory/store.py`、`_save_facts` | `tools/memory.py`、去重与更正测试 |
| 模型可调用的服务端能力 | `tools/base.py` 和 `tools/__init__.py` | 参数校验、`ctx.user_id`、工具结果和并发隔离 |
| 页面创作要求、回答格式 | `scene.py` 的 `SCENE_PROMPT`、`scene_tools` | `world.py` 的两个提示词、`apply_scene` 和动作校验 |
| 一个页面特有的行为 | 生成文档的 `scene.registerAction` 或模型返回的 `define` | 动作能否重新安装、实例切换后是否还可用 |
| 新增通用浏览器操作 | `world.py` 的 `Operation` 与 `runtime.js` 的 `run` | `live_scene_schema`、`persistentEdits`、`SavedPlace.check_changes` 和浏览器测试 |
| 输入框、加载动画、语音、菜单 | `scene.html`、`scene.css`、`scene.js` | 移动端视口、`inputSpace()`、加载失败与重试 |
| 刷新恢复、跨标签页、版本冲突 | `places.js`、`scene_archive.py`、`server.py` | `frame.js`、`workspace.js`、未同步草稿和服务端恢复测试 |

动手前，先确定这个能力需要访问哪一侧的数据。如果只操作当前画面，优先使用页面动作。如果必须读取服务器资源或调用后端能力，再考虑增加 Python 工具。若仅是调整模型在现有能力之间如何选择，先定位对应提示词。

### 10.2 增加 Python 工具的最小示例

下面的示例演示工具接口，项目默认未注册这个工具。它只统计文本长度，便于单独调试。`ctx` 由 Agent 提供，涉及个人数据时应从 `ctx.user_id` 取用户身份。

```python
from my_agent.tools import Tool, ToolContext, ToolResult


def count_characters(args: dict, ctx: ToolContext) -> ToolResult:
    text = args.get("text")
    if not isinstance(text, str):
        return ToolResult(content="请提供字符串参数 text。")
    return ToolResult(content=f"字符数量为 {len(text)}。")


counter = Tool(
    name="count_characters",
    description="统计传入字符串的字符数量。",
    parameters={
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    },
    handler=count_characters,
)
```

对只在本轮有效的中间工具，设置 `replay_intermediate=False`。本轮模型和调试台仍能查看结果，后续对话会跳过对应的工具调用和工具响应。最终答复始终保留。

已有 Agent 实例时调用 `agent.register_tool(counter)` 即可给该实例增加工具。需要每次启动都可用时，可参考 [`build_default_registry()`](../src/my_agent/tools/__init__.py#L18) 的注册方式。示例返回的 `ToolResult.final` 默认是 `False`，模型还需要读完结果再提交回答。可运行的注册测试见 [`test_custom_tool_can_be_registered`](../tests/test_agent_loop.py#L284)。

### 10.3 用测试读代码

从项目根目录执行。第一次建议先跑两个小测试，随后再看完整回归。

```bash
# 一次普通的记忆检索和回答
uv run pytest -q tests/test_agent_loop.py::test_search_then_respond

# 一次页面检查、执行失败、修正成功和最终记忆保存
uv run pytest -q tests/test_world.py::test_live_inspect_repair_and_memory_are_scoped_to_one_turn

# 全部 Python 测试和静态检查
uv run pytest -q
uv run ruff check src tests scripts
```

| 想确认的行为 | 直接读这些测试 |
| --- | --- |
| 启动入口、必填配置、时间与提示规则 | [test_main.py](../tests/test_main.py)、[test_config.py](../tests/test_config.py)、[test_system_prompt.py](../tests/test_system_prompt.py) |
| 多次调用、重复请求、并发时轨迹是否串用户 | [test_agent_loop.py](../tests/test_agent_loop.py) |
| 去重、更正、旧记忆是否保留 | [test_memory_dedup.py](../tests/test_memory_dedup.py)、[test_memory_correction.py](../tests/test_memory_correction.py) |
| 助手设定版本、长度限制与回滚 | [test_assistant_profile.py](../tests/test_assistant_profile.py) |
| 开场只读、整页生成、预览和截断 | [test_scene.py](../tests/test_scene.py) |
| 浏览器回执、查询上限、场景切换、存档冲突和错误恢复 | [test_world.py](../tests/test_world.py) |
| 真正的 iframe、按钮、画布、动画边界、刷新和草稿恢复 | [scene_browser.cjs](../tests/scene_browser.cjs) |

[`make_agent()`](../tests/test_agent_loop.py#L104) 用可预设回复的 `FakeLLM`、模拟的向量编码和记忆存储、PostgreSQL 会话临时表拼出测试实例。给 `FakeMessage` 排好先后顺序，就可以观察同一轮请求怎样变化。Python 测试适合验证控制逻辑，无法评价真实模型画出的人物质量。

浏览器测试需要 Node、Playwright 和 Chromium。项目默认访问 8000 端口，也可设置 `SCENE_OFFLINE=1` 完全离线运行。脚本拦截会话、调试记录和存档请求，检查日志加载、账号切换、页面操作和计划执行。

```bash
node tests/scene_browser.cjs
```


---

**第一次跟代码时可以只设四个断点。** 在 `scene.js → requestScene()` 看浏览器发出了什么，在 `agent.py → _run_turn()` 看模型拿到了什么，在 `runtime.js → apply()` 看画面发生了什么，最后在 `places.js → commit()` 看哪些内容真正进入存档。沿着这四处走完一次，再深入记忆或动画模块会容易得多。
