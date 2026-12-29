# PostgreSQL 运维

## 数据归属

应用必需的 PostgreSQL 连接串为 `DATABASE_DSN`。Qdrant 继续保存向量记忆。

| Schema | 内容 | 管理方式 |
| --- | --- | --- |
| `core` | 对话、预检索与写入回执、助手设定、调试轨迹、场景、计划和站内投递 | [8 张核心表](../scripts/core.sql)由管理员初始化 |
| `platform` | 成员、工作区、操作定义、版本和回执 | 由平台管理 |
| `ws_…` | 助手按需求定义的业务表、索引和视图 | 一个工作区一个 Schema |

[连接管理](../src/my_agent/database.py)为核心与工作区共用一个连接池。核心查询显式选择搜索路径。工作区的建表、执行角色都没有 `core` 的使用权。不要在应用配置中使用管理员账号。

场景保存、计划编辑使用同一把按用户区分的事务锁，场景版本和过期计划清理一起提交。读取场景时在一条查询内取回路线和文档。每个地点的源码和修改独立存放在 `scene_documents`，路线只保存地点元数据和文档大小。页面与应用发布仍各有自己的事务。

## 首次安装

已有本项目专用的 Docker PostgreSQL 18 容器和空数据库时，在项目根目录执行一次。

```bash
uv sync
uv run python scripts/init_workspace.py --container postgres_18 --database my_agent
```

[初始化脚本](../scripts/init_workspace.py)通过容器内的 `psql` 执行[平台 SQL](../scripts/workspace.sql)和[核心表初始化](../scripts/init_core.sql)，默认管理员为 `postgres`，本机映射端口为 5432。容器参数、管理员名和宿主端口可用 `--help` 查看。数据库需事先存在。脚本创建专用登录角色 `ma_service`、生成随机口令、把 `DATABASE_DSN` 写入本机 `.env` 并限制文件权限。已有连接串时脚本会退出。不要提交、打印或发送连接串。

首次配置环境变量后重启原来的应用进程。容器已初始化的环境以后只要启动数据库和应用即可。服务统一读取 `DATABASE_DSN`。已有环境不要重复初始化。

## 对话记忆升级

在已安装的数据库中，由管理员运行一次[升级脚本](../scripts/turn_memory.sql)。以下示例使用本地开发容器。

```bash
docker exec -i postgres_18 psql -X -v ON_ERROR_STOP=1 -U postgres -d my_agent -f - < scripts/turn_memory.sql
```

脚本只增加两个可空的 JSONB 列，可以重复执行。`chat_turns.prefetch` 保存该轮沉浸对话的预检索，`turn_memory_stats.results` 保存与候选顺序对应的写入回执。旧记录沿用原有消息和统计，不补写推测的结果。清理调试轨迹不会删除对话里的召回信息。

## 备份、恢复与验证

日常备份需覆盖整个 PostgreSQL 数据库、角色与授权、Qdrant 和受保护配置。数据库里包含个人对话和场景代码。限制备份的文件权限，不要把连接串和内容提交到仓库。

恢复前停写，备份当前数据库并核对备份时间点之后的写入。先在隔离环境核对对话、场景版本和计划，确认增量已处理再恢复服务。

用[项目测试](../README.md#验证)检查代码与权限。核心表测试运行在临时表中，恢复的数据需另行核对。事务锁测试见 [test_postgres.py](../tests/test_postgres.py)。

## 详情保留策略

[维护脚本](../scripts/retention.sql)由数据库管理员手动执行。应用不会自动清理这两项详情。脚本默认只统计过期数量。

```bash
docker exec -i postgres_18 psql -X -U postgres -d my_agent -f - < scripts/retention.sql
```

| 数据 | 建议保留期限 | 执行清理后的效果 |
| --- | --- | --- |
| `core.debug_runs.trace` | 90 天 | 清空压缩的调用详情，保留摘要、状态、耗时和关联轮次 |
| `platform.receipts.result` | 30 天 | 将详情设为 JSON null，保留工作区、用户、请求 ID 和签名。相同请求再次提交会提示查询现有数据，不会再次执行 |

期限按创建时间计算，可在脚本顶部调整。确认统计结果并完成备份后，在上面命令的 `-f -` 前添加 `-v apply=true` 才会更新数据库。两项更新共用一个事务。脚本不清除对话、长期记忆、记忆写入统计、场景、计划或工作区业务数据。调试摘要仍可能含个人信息。
