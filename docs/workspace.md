# 用对话创建 PostgreSQL 应用

## 先试一次

启用后，刷新已打开的沉浸页面，使用自己的账号进入。可以分三步验证。

1. 说「在这里做一个物品登记簿，记录名称、位置和数量，支持新增和搜索。希望下次进来还能继续用，也能直接跟你说来登记。」
2. 用新组件录入一项，核对宿主弹出的操作和参数，确认后刷新。页面应从已发布的查询重新加载记录。
3. 再说「帮我登记两支放在书桌上的铅笔」。助手应复用同一工作区的操作。可以要求它重新读取物品列表核对结果。

这是使用示例。平台没有内置登记簿表或对应的业务接口。具体界面、表名和交互由助手生成。已有页面里的旧草稿不会自动转换成业务表，迁移旧数据需明确提供来源和范围。

## 首次安装

已有本项目专用的 Docker PostgreSQL 18 容器和空数据库时，在项目根目录执行一次。

```bash
uv sync
uv run python scripts/init_workspace.py --container postgres_18 --database my_agent
```

[初始化脚本](../scripts/init_workspace.py)通过容器内的 `psql` 执行[平台 SQL](../scripts/workspace.sql)和[核心表初始化](../scripts/init_core.sql)，默认管理员为 `postgres`，本机映射端口为 5432。容器参数、管理员名和宿主端口可用 `--help` 查看。数据库需事先存在。脚本创建专用登录角色 `ma_service`、生成随机口令、把 `DATABASE_DSN` 写入本机 `.env` 并限制文件权限。已有连接串时脚本会退出。不要提交、打印或发送连接串。

首次配置环境变量后重启原来的应用进程。容器已初始化的环境以后只要启动数据库和应用即可。服务统一读取 `DATABASE_DSN`。日常运维见[数据库说明](postgresql.md)。

## 数据在哪里

| 数据 | 位置 | 边界 |
| --- | --- | --- |
| 聊天、调试记录、场景、计划 | PostgreSQL 的 `core` | 按用户划分，场景保存页面文档、修改和应用绑定 |
| 长期记忆 | 原有 Qdrant | 沿用原有记忆流程 |
| 工作区与成员 | PostgreSQL 的 `platform.workspaces`、`workspace_members` | 一个用户可以属于多个工作区，个人空间按需创建 |
| 应用及已发布操作 | `platform.applications`、`operations`、`schema_versions` | 应用名在工作区内唯一，每次发布有版本和增量定义 |
| 写入回执 | `platform.receipts` | 按工作区、调用用户和请求 UUID 去重，包含返回数据 |
| 业务表、视图、索引、约束 | `ws_<去掉连字符的工作区 UUID>` | 每个工作区一个独立 Schema，同一空间的应用可以引用相同的表 |

备份时需同时保留 PostgreSQL 数据和角色授权、Qdrant 以及本机的受保护配置。重建场景不会清空业务表。日志、写入回执和对话都可能包含业务内容，默认不自动清理。管理员可按[详情保留策略](postgresql.md#详情保留策略)清除旧回执的返回内容，保留请求标识和签名用于去重。

## 从助手到页面

[工具](../src/my_agent/workspace/tool.py)向模型提供一个 `workspace` 工具。开场和自主活动不注册这个工具。聊天中的创建、发布和写入需要引用用户本轮的委托原文。工具中间结果只用于当轮推理，调试记录仍按项目原有策略保留。进入已绑定的页面聊天时，服务端带上经过成员校验的操作签名。签名过长时只列出一部分操作名，具体定义由助手按需再查。

| 操作 | 用途 |
| --- | --- |
| `list` | 列出调用用户的工作区和权限 |
| `create` | 创建有独立名称的共享空间，创建者为 owner |
| `describe` | 查询表结构、约束、索引、注释、应用版本和操作。管理员指定应用时可查看操作 SQL |
| `publish` | 首次可省略工作区，自动使用当前用户的个人空间。新应用传版本 0，更新传已读到的当前版本 |
| `invoke` | 通过绑定、操作名和具名参数执行已发布操作。页面和助手共用执行器 |

下面是一次最小的发布请求。实际调用时 `request` 来自本轮消息。

```json
{
  "op": "publish",
  "request": "做一个物品登记簿",
  "release": {
    "app": "inventory",
    "version": 0,
    "ddl": [
      "CREATE TABLE inventory_items (id uuid DEFAULT gen_random_uuid() PRIMARY KEY, name text NOT NULL, quantity integer NOT NULL CHECK (quantity > 0))"
    ],
    "operations": [
      {
        "name": "add",
        "description": "新增一项物品",
        "parameters": [{"name": "name", "type": "text"}, {"name": "quantity", "type": "integer"}],
        "sql": "INSERT INTO inventory_items(name, quantity) VALUES ($1, $2) RETURNING id"
      },
      {
        "name": "list_items",
        "description": "按名称读取物品",
        "sql": "SELECT id, name, quantity FROM inventory_items ORDER BY name, id LIMIT 100"
      }
    ]
  }
}
```

发布成功得到 `binding = {workspace, app, version}`。助手将其放入 `scene.binding`，随 HTML 或原地操作一起交给宿主。每个地点绑定一个应用，多个组件可调用该应用的不同操作。宿主通过 [消息通道](../src/my_agent/static/scene/frame.js)和 [调用模块](../src/my_agent/static/scene/operations.js)转发请求。页面只能指定操作名和参数。

```js
async function refresh() {
  try {
    const {rows} = await scene.invoke('list_items');
    output.textContent = rows.map(item => item.name + ' × ' + item.quantity).join('，');
  } catch (error) {
    statusLine.textContent = error.message;
  }
}
scene.on('reply', refresh);
saveButton.onclick = async () => {
  try {
    await scene.invoke('add', {name: nameInput.value, quantity: Number(quantityInput.value)});
    await refresh();
  } catch (error) {
    statusLine.textContent = error.message;
  }
};
```

示例中的控件由生成页面创建。初始化、恢复和聊天回复会触发 `reply`。页面读操作直接执行。写操作先返回描述，再由前台宿主结合用户激活状态请求确认，确认后用相同的请求 ID 提交。普通点击不会调用模型。用户主动发消息创建功能或增改数据时，会发生工具调用和常规的模型回复。

## 共享成员

个人空间仅供自己使用。希望共享时，可以让助手「创建一个叫家庭的共享工作区，并告诉我工作区 UUID」。由可信本机管理员在项目根目录管理成员。下面示例中 `u1` 是创建者，`u2` 是新成员。将 `<工作区UUID>` 整体替换后执行。

```bash
uv run python scripts/workspace_member.py '<工作区UUID>' u1 u2 member
```

| 角色 | 能力 |
| --- | --- |
| owner | 管理共享成员、发布、读写 |
| admin | 发布、读写 |
| member | 使用已发布的读写操作 |
| viewer | 使用已发布的读操作 |

用 `remove` 替换末尾的角色即可撤销权限。助手和页面没有授权成员的工具。共享成员可让自己的助手列出空间、查看应用并绑定到自己的页面。共享数据不会自动共享场景、记忆或聊天。

## 执行边界与排查

- [语句检查](../src/my_agent/workspace/sql.py)解析单条 PostgreSQL 语句，为所有表引用补上工作区 Schema。表名不带库名或 Schema。输入通过驱动绑定到 `$1`、`$2` 等位置，参数类型见[协议](../src/my_agent/workspace/models.py)。支持常用查询、连接、聚合、插入以及带 WHERE 的更新和删除。拒绝多语句、CTE、子句建表、系统表和未列入允许范围的函数。
- [存储层](../src/my_agent/workspace/store.py)共用最多 6 条连接，每次在事务内检查成员和版本。DDL 和业务执行分别使用工作区专属的 `_ddl` 和 `_run` 角色。运行角色无建表权限，两个角色均无平台 Schema 使用权。初始化用的管理员凭据不交给应用。
- 目前支持建表、新增列、建索引、建视图及表列注释。发布按工作区串行，预解析新增操作，任一步失败则该次发布回滚。未提到的操作保留。没有删表、删列、自动回退或有损迁移功能。
- 每条语句超时 4 秒，锁等待上限 1.5 秒。单次读取最多返回 200 行，更多数据用 `more` 标记。写入直接影响超过 200 行时回滚。返回内容最多 128000 字节。大表应使用索引和分页。重复提交同一写请求 ID 可以获取原回执，发起新的点击会产生新的 ID。
- 应用发布与场景存档是两个独立事务。如果应用已升级但页面未同步，旧绑定会被拒绝。可以告诉助手「查看这个应用的最新版本，保留原有数据，修复当前页面的绑定」。重新开场后也能通过 `list` 和 `describe` 找回应用。其他标签页和成员的修改需重新查询才能看到。
- **只适合可信本机使用。** 当前服务仍从 `user_id` 取身份，没有登录验证。原文匹配无法独立判断用户意图，浏览器确认也不能充当服务端鉴权。对外开放前需要真实会话、服务器端授权确认、配额和审计。现阶段只接入本机一个 PostgreSQL 库，未实现跨库路由。

## 测试

```bash
uv run pytest -q
RUN_WORKSPACE_TESTS=1 uv run pytest -q tests/test_workspace.py
```

两条命令都需要 PostgreSQL，核心存储测试使用单独会话的临时表。第二条命令还会验证工作区和核心库之间的权限隔离。真实集成测试在外层事务内创建临时身份和空间，结束时回滚。浏览器用例在 [scene_browser.cjs](../tests/scene_browser.cjs) 中，通过模拟接口验证绑定、取消、确认和刷新，不请求真实模型。
