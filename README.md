# my-agent

通过对话创造和维护一个持续存在的交互世界。助手可以生成界面、记住偏好、安排未来的行动，也能让聊天和页面操作同一份业务数据。

[产品愿景](docs/vision.md) · [当前进度](docs/roadmap.md) · [架构索引](docs/architecture.md) · [设计决策](docs/decisions.md) · [代码导读](docs/code-guide.md) · [开发约定](AGENTS.md)

## 启动

需要 Python 3.11+、uv、PostgreSQL 和 Qdrant。仅限可信本地环境，`user_id` 用于数据分区，没有登录鉴权。调试记录可能含对话原文、记忆和场景代码。

- **首次部署**时将 [.env.example](.env.example) 复制为 `.env`，填写 `OPENAI_API_KEY`，再按[首次安装](docs/postgresql.md#首次安装)初始化专用数据库。脚本会写入 `DATABASE_DSN`。
- **已有环境**保留 `.env`。旧库如果缺少对话记忆明细列，先按[升级说明](docs/postgresql.md#对话记忆升级)更新。

在项目根目录启动已初始化的环境。下例使用本机开发容器名，已运行的进程无需重复启动。

```bash
docker start postgres_18 qdrant
uv run my-agent
```

默认监听 `127.0.0.1:8000` 并启用热重载。打开[调试台](http://127.0.0.1:8000/)，填写用户 ID 后点「沉浸交互」。也可直接进入[示例场景](http://127.0.0.1:8000/scene?user_id=u1)或查看 [HTTP 接口](http://127.0.0.1:8000/docs)。

## 体验

沉浸页底部保留输入入口。支持语音识别的浏览器可以用麦克风填写草稿，确认后发送。聊天与调试台共享同一用户的记忆，写入详情只在调试台查看。

| 想尝试的事 | 怎么做 | 详细说明 |
| --- | --- | --- |
| 和助手互动 | 首次进入等待开场。试试「给自己戴顶帽子，颜色你挑」。刷新恢复原场景，从「…」可返回上一场景、查看文字或重新开场 | [场景与存档](docs/scene-runtime.md) |
| 让助手安排未来的事 | 说「十分钟后提醒我休息」，或交代一个到时需要判断的目标。从「… → 计划与提醒」查看、暂停、取消或开启在线浏览器通知 | [调度与预算](docs/scheduling.md) |
| 创建持久应用 | 说「做个物品登记簿，能在页面和聊天中增改，刷新后继续用」。可继续说「保存时直接提交，删除时先问我」调整页面交互 | [工作区](docs/workspace.md) |
| 查看发生了什么 | 在调试台选择同一用户，按来源筛选。展开详情，对照模型输出、交付回执和记忆写入结果。「清空视图」仅清空当前显示 | [排查步骤](docs/code-guide.md#debug) |

## 验证

Python 测试使用模拟模型，核心存储用 PostgreSQL 会话临时表。`RUN_WORKSPACE_TESTS=1` 还会在可回滚事务中验证工作区和权限。浏览器测试需 Node、Playwright 和 Chromium，可用 `CHROME_BINARY` 指定浏览器。离线模式直接读取静态文件，拦截 HTTP 和 WebSocket 请求。

```bash
uv run ruff check src tests scripts
RUN_WORKSPACE_TESTS=1 uv run pytest -q
SCENE_OFFLINE=1 node tests/scene_browser.cjs
```

涉及数据维护时先阅读[备份、恢复和保留策略](docs/postgresql.md)。
