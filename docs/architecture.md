# 架构索引

运行入口是 [`my_agent:main`](../src/my_agent/__init__.py)。[server.py](../src/my_agent/server.py) 创建 FastAPI 应用、共享 `Agent` 和场景存档服务，挂载静态文件与调度路由。应用生命周期管理到期任务和数据库连接池。每轮对话独立创建 `Turn`。

## 按入口追踪

| 入口 | 关键模块与职责 | 继续阅读 |
| --- | --- | --- |
| `/` → `POST /chat` | [调试台](../src/my_agent/static/index.html) → [Agent](../src/my_agent/agent.py) → [Turn](../src/my_agent/turn.py)。组装上下文、执行工具、记录有效历史 | [对话与记忆](code-guide.md#agent) |
| `/scene` → `WS /scene/ws` | [浏览器外壳](../src/my_agent/static/scene/scene.js) 与 [SceneDelivery](../src/my_agent/scene.py) 交互。一次连接处理一轮开场或对话，操作在沙箱内执行 | [运行协议](scene-runtime.md) |
| `/scene/state`（GET、PUT、PATCH） | [places.js](../src/my_agent/static/scene/places.js) 收集已确认的页面修改，[SceneArchive](../src/my_agent/scene_archive.py) 按版本读写路线和地点文档 | [存档范围](scene-runtime.md#场景存档) |
| `WS /scene/events`、`/scene/agenda`（GET、POST）、后台计时 | [transport](../src/my_agent/scheduler/transport.py) 处理连接与后台任务，[engine](../src/my_agent/scheduler/engine.py) 领取、校验、确认，[model](../src/my_agent/scheduler/model.py) 处理委托和决策 | [调度机制](scheduling.md) |
| `POST /workspace/invoke`、聊天中的 `workspace` 工具 | [宿主](../src/my_agent/static/scene/operations.js)和[工具](../src/my_agent/workspace/tool.py)共用[工作区执行器](../src/my_agent/workspace/store.py)。按成员、应用版本和参数执行已发布的操作 | [工作区协议](workspace.md#从助手到页面) |
| `GET /debug/runs`、`GET /debug/runs/{run_id}` | [DebugRun](../src/my_agent/debug_log.py) 记录各来源执行轨迹。列表读摘要，详情读压缩轨迹。查看记录不调用模型 | [按症状排查](code-guide.md#debug) |

## 数据和事务边界

- **按用户**。PostgreSQL `core` 保存可回放对话、助手设定、调试记录、场景、计划和投递。Qdrant 保存用户长期事实。调试轨迹不参与对话回放。
- **按工作区**。PostgreSQL `platform` 保存成员、操作版本和请求回执，`ws_…` 保存业务关系表。共享工作区不会共享个人记忆或场景。详见[数据归属](postgresql.md#数据归属)。
- **按页面实例和标签页**。沙箱运行临时交互，`sessionStorage` 保存本地副本和显式标记的草稿。业务记录独立于页面，场景回退不会撤销已提交的写入。

场景保存与过期地点计划清理共用按用户加锁的短事务。发布应用、交付画面、保存对话、写入向量记忆各自确认。遇到部分失败，先查哪个环节已提交，再决定恢复范围。
