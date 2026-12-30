# 计划、调度和自主活动

在沉浸页的「… → 计划与提醒」查看、暂停、恢复和取消安排。暂停自主活动会停用自主计划与定时决策。固定提醒、页面自己的脚本和动画仍可运行。

## 浏览器通知

在「计划与提醒」点击「开启浏览器通知」，按浏览器提示授权。即使站点权限已经允许，也要为当前账号单独开启。通知可能在锁屏展示站内新消息的正文。关闭按钮只停用本浏览器当前账号的通知，不取消任务。未询问、拒绝、设备不支持、权限撤销或通知失败时，站内消息仍可查看。

[宿主](../src/my_agent/static/scene/notifications.js)从同一个站内收件箱接收消息。仅尝试开启后到期且不超过一分钟的未确认消息。在支持 [Notifications API](https://developer.mozilla.org/en-US/docs/Web/API/Notifications_API/Using_the_Notifications_API) 和 [Web Locks](https://developer.mozilla.org/en-US/docs/Web/API/LockManager/request) 的浏览器中，通过本地存储按用户和投递 ID 去重，同源标签页共享记录。浏览器请求、报告展示、报告失败和用户在站内确认分别记录。页面关闭或连接中断时无系统通知保证，离线推送见[提案](capabilities.md)。

当前权限和开关状态随本轮对话传给模型。生成页面不负责申请权限或另设计时器。调试详情按首次固定投递的标识关联站内确认时间和浏览器反馈。最近 64 条浏览器回执存在该用户的计划文档中，无需修改表结构。

## 固定提醒和定时决策

模型通过 [`schedule`](../src/my_agent/scheduler/model.py) 管理用户委托。用户明确的时间、频率和条件优先。只给出目标时，模型可根据上下文选择检查时机，向用户说明安排。

| `put` 的字段，二选一 | 到期行为 | 模型成本 |
| --- | --- | --- |
| `text` 固定正文 | 直接写入站内收件箱。周期发送须用 `repeat_request` 引用委托中的频率要求 | 不调用 |
| `intent` 目标和条件 | 根据当时证据决定行动或静默。定期检查不保证每次发消息 | 同一账号同时领取的目标合并为一次决策 |

写操作用 `request` 引用一条用户消息的连续原文。跨轮委托需同时用 `confirmation` 引用本轮完整确认。程序核对来源，模型判断用户同意的范围。页面、助手提议、召回记忆不能代替用户确认。

到期时 `reflect()` 读取委托与确认原文、计划时间、最近 32 轮以内带时间的对话正文（总计最多 16,000 字符）、相关记忆、环境和近期活动。明确更正优先于任务概括。必要条件缺乏依据时，模型可以返回 `{}`。

- 可用页面优先领取，后台留出约 20 秒。页面支持 `live_reply` 时，模型可用 `delivery="scene"` 在现场说话，也可执行已注册活动或安排后续计划。
- 无页面时可更新助手的 `planning.life`、保持安静或发送站内消息。选择站内投递的消息进入收件箱，下次连接后可见。用户确认后同账号标签页同步移除。
- 服务停机时无法准点执行。恢复后同一周期任务错过多次只处理一次，随后推进到下个时间点。

## 场景自主计划

对话可在 `respond_to_user` 中附带 `planning`，无需单独请求规划。浏览器确认地点和存档版本后，[调度器](../src/my_agent/scheduler/engine.py)才接纳规划。开场也可以规划。计划无效时保留已交付的回答。

以下示例假设页面已注册活动 `rest` 和对象 `work`。

```json
{
  "life": {"intention": "继续完善先前的作品"},
  "plans": [
    {"key": "break", "intent": "休息", "kind": "action", "name": "rest",
     "trigger": {"after_seconds": 120}, "resources": ["actor"],
     "requires": ["work"], "duration": 20, "conflict": "defer", "ttl": 300},
    {"key": "phase", "intent": "延续进度", "kind": "state",
     "trigger": {"after_seconds": 600}, "args": {"stage": 2}},
    {"key": "next", "intent": "稍后再决定", "kind": "wake",
     "trigger": {"after_seconds": 1800}}
  ]
}
```

- `life` 在地点之间延续助手自身的简短状态，按键合并，`null` 删除。自主计划最长覆盖未来一天。`plans` 按同一地点的 `key` 更新，`cancel` 接受键数组。不能覆盖其他地点或用户暂停的计划，不能创建用户委托。
- [Trigger](../src/my_agent/scheduler/models.py) 支持 `at`（ISO 时间）、`after_seconds` 或 `daily`（`HH:MM`）。前两者可加 `every_seconds`，每日可加 `weekdays`（周一至日为 1–7）。无时区的时间按 `TIMEZONE` 解释。自主计划另支持 `event`、环境字段相等条件 `when` 和截止点 `expires_at`。
- `action` 只调用 `scene.registerActivity(name, fn, description)` 注册的活动。`fn(args, fx, scene)` 要响应取消、等待动画完成并在 8 秒内返回。普通聊天动作不会自动开放。
- `state` 按到期顺序合并绝对值，冲突字段取最后一次写入。用 `scene.on('world', fn)` 幂等呈现完整状态，恢复时可读 `scene.world`。
- `wake` 请求一次决策。可给 `answer`、已开放的 `action` 和 `args`、后续 `planning` 或空对象。`note` 仅供调试。自主决策不能执行工具、生成整页、写用户记忆或修改助手设定。

## 环境与返回

[事件通道](../src/my_agent/scheduler/transport.py)通过 `/scene/events` 同步消息、环境和活动。可见页面按最近截止时间或约每 20 秒同步。输入草稿、等待回复、后台或文字视图会阻止现场活动。

页面用 `scene.environment` 和 `scene.on('environment', fn)` 读取日期、时间、星期和时区。通过 `agent.agenda.update_environment(user_id, values)` 提交扩展字段后，计划可订阅 `字段名.changed`。当前未接入定位、天气、节假日或精确日出日落数据源。

<a id="return"></a>
### 用户回到已有场景

1. 先[恢复场景](scene-runtime.md#场景存档)。跨标签页共享有效在线时间。首次观测不算返回，暂停时段不计入离开时间。默认离开满 `AUTONOMOUS_RETURN_SECONDS`（1800 秒）后记录 `presence.returned`。
2. 单独返回事件默认等 5 秒。用户先说话时把事件交给本轮对话。地点或版本改变、90 秒内没有合适机会时放弃此次主动互动。
3. 已安排的返回活动可直接执行。需要决策时，把返回、跨日和到期唤醒合并，最多请求一次模型。可沉默、说话、行动或组合。当前客户端现场展示的台词保留在近期主动消息中，不重复入箱或写到聊天历史。
4. 空闲心跳每 5 分钟落库，最后一个连接断开时保存最近一次有效心跳。异常退出可能丢失部分观测，恢复时最多扣除 5 分钟不确定时长。读档和心跳本身不调用模型。

## 冲突和恢复

| 情况 | 处理 |
| --- | --- |
| 多个页面或后台并发 | [计划存储](../src/my_agent/scheduler/store.py)用按用户加锁的短事务领取 40 秒租约。推理与等待浏览器期间不持有数据库写锁 |
| 资源互斥 | `resources` 标识资源，默认全局互斥。`duration` 表示成功后的占用秒数。冲突策略有 `defer`、`skip` 和 `reconsider` |
| 用户对话、取消、替换或超时 | 后台任务出队时复查租约，现场执行前核对地点和版本，提交前再次校验。失效结果不提交，未确认的动作不自动重放 |
| 地点或组件移除 | 存档事务清理已移出路线的地点状态和计划。执行前检查 `requires` 和活动表。尽量用 `fx` 处理临时效果，任意脚本无法完全回滚 |
| 长时间离开 | 合并状态，离线至少半小时后跳过错过的短动作。这个门槛独立于返回互动门槛 |

## 调用预算

两类决策都在请求前占用额度，关闭自动重试。配置见 [.env.example](../.env.example)。

| 类型 | 默认限制 |
| --- | --- |
| 普通自主唤醒，含返回互动 | 至少间隔 900 秒，近一小时 3 次，近 24 小时 12 次。对话后冷却 300 秒，环境变化默认合并 60 秒 |
| 用户委托的定时决策 | 每人滚动 24 小时最多 `SCHEDULED_DAILY=24` 次。超额跳过本次，周期任务推进到下次 |

在调试台分别筛选「自主活动」和「定时决策」，对照触发条件、决策、执行与确认。验证用例见[定时委托](../tests/test_reminder_dialogue.py)和[调度器](../tests/test_scheduler.py)。
