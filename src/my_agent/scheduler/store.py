"""按用户事务化保存有界的计划与运行状态。所有时间使用 UTC 秒，日历按配置时区解释。"""

import json
import time
from contextlib import contextmanager
from uuid import uuid4

from psycopg import Cursor
from psycopg.types.json import Jsonb

from my_agent.database import Database

from .models import Plan, Planning, environment, local


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def blank():
    return {
        "plans": {},
        "reminders": {},
        "life": {},
        "worlds": {},
        "locks": {},
        "calls": [],
        "events": {},
        "recent": [],
        "enabled": True,
        "epoch": 0,
        "lease": None,
    }


def merge(old, patch):
    result = {**old, **patch}
    result = {k: v for k, v in result.items() if v is not None}
    if len(dump(result)) > 4096 or len(result) > 64:
        raise ValueError("状态容量已满")
    return result


def record(doc, key, status, now):
    doc["recent"] = (doc["recent"] + [{"key": key, "status": status, "time": now}])[
        -12:
    ]


def entry(plan: Plan, now: float, place=None):
    due = plan.trigger.next_time(now)
    if due is not None and due <= now:
        raise ValueError("时间已过，请指定未来时间")
    expiry = plan.expires_at
    end = None
    if expiry:
        if not expiry.tzinfo:
            expiry = expiry.replace(tzinfo=local(now).tzinfo)
        end = expiry.timestamp()
        if end <= (due or now):
            raise ValueError("失效时间早于触发时间")
    if place:
        end = min(end or now + 86400, now + 86400)
        if due and due > end:
            raise ValueError("自主计划只安排未来一天")
    return {
        "spec": plan.model_dump(mode="json", exclude_none=True),
        "due": due,
        "expires": end,
        "place": place,
        "paused": False,
        "token": uuid4().hex,
    }


def finish(group, key, status, doc, now):
    task = group[key]
    spec = Plan.model_validate(task["spec"])
    due = spec.trigger.next_time(now, task["due"])
    record(doc, key, status, now)
    if not spec.trigger.event and (
        due is None or due >= (task["expires"] or float("inf"))
    ):
        del group[key]
    else:
        task.update(due=due, token=uuid4().hex)


def revise(doc, planning: Planning, place, now):
    # 只有助手自己的计划可被这条路径替代。用户提醒单独管理。
    plans = doc["plans"].copy()
    for key in planning.cancel:
        if plans.get(key, {}).get("place") == place:
            del plans[key]
    for plan in planning.plans:
        existing = plans.get(plan.key)
        if existing and (existing["place"] != place or existing["paused"]):
            raise ValueError("计划属于其他地点或已被用户暂停")
        plans[plan.key] = entry(plan, now, place)
    if len(plans) > 32:
        raise ValueError("计划数量已满")
    doc.update(life=merge(doc["life"], planning.life), plans=plans)


def describe(doc, now):
    result = {}
    for group in ("plans", "reminders"):
        result[group] = [
            {
                "key": key,
                "intent": t["spec"]["intent"],
                "kind": t["spec"]["kind"],
                "at": local(t["due"]).isoformat() if t["due"] else None,
                "trigger": t["spec"]["trigger"],
                "place": t["place"],
                "paused": t["paused"],
            }
            for key, t in doc[group].items()
        ]
    return dict(
        **result,
        life=doc["life"],
        enabled=doc["enabled"],
        environment={**doc.get("signals", {}), **environment(now)},
        recent=doc["recent"][-5:],
        pending=list(doc["events"].values()),
        messages=doc.get("messages", []),
    )


class AgendaStore:
    def __init__(self, database: Database, clock=time.time):
        self.db = database
        self.clock = clock
        self.changed = lambda: None

    @contextmanager
    def edit(self, user):
        with self.db.transaction(user) as db:
            row = db.execute(
                "SELECT data, extract(epoch FROM due)::float8 FROM agendas WHERE user_id=%s",
                (user,),
            ).fetchone()
            doc = row[0] if row else blank()
            before = dump(doc)
            yield doc, db
            if row and dump(doc) == before:
                return
            due = min(
                (t["due"] for t in doc["reminders"].values() if not t["paused"]),
                default=None,
            )
            db.execute(
                """INSERT INTO agendas VALUES (%s, to_timestamp(%s), %s)
                   ON CONFLICT (user_id) DO UPDATE SET due=excluded.due, data=excluded.data""",
                (user, due, Jsonb(doc)),
            )
        if due is not None and (not row or due != row[1]):
            self.changed()

    def read(self, user):
        with self.db.transaction() as db:
            row = db.execute(
                "SELECT data FROM agendas WHERE user_id=%s", (user,)
            ).fetchone()
        return row[0] if row else blank()

    def view(self, user):
        return describe(self.read(user), self.clock())

    def sync_route(self, db: Cursor, user: str, places: set[str]):
        """与路线提交共用事务。菜单、对话及路线裁剪都只清理已移除的地点。"""
        row = db.execute(
            "SELECT data FROM agendas WHERE user_id=%s", (user,)
        ).fetchone()
        if not row:
            return
        doc = row[0]
        removed = [k for k, task in doc["plans"].items() if task["place"] not in places]
        stale = doc["worlds"].keys() - places
        revoked = doc["lease"] and doc["lease"]["stamp"]["place"] not in places
        if not (removed or stale or revoked):
            return
        for key in removed:
            del doc["plans"][key]
            record(doc, key, "superseded", self.clock())
        for place in stale:
            del doc["worlds"][place]
        if revoked:
            doc["lease"] = None
        # 用户提醒和它们的下一次到期时间独立于地点。
        db.execute("UPDATE agendas SET data=%s WHERE user_id=%s", (Jsonb(doc), user))

    def update_environment(self, user, values):
        """外部数据源可在获取数据后提交一份增量。这里不发起网络请求。"""
        if any(
            k in environment(self.clock())
            or not isinstance(k, str)
            or len(k) > 48
            or type(v) not in (str, int, bool, type(None))
            for k, v in values.items()
        ):
            raise ValueError("无效的环境字段")
        with self.edit(user) as (doc, _):
            updated = merge(doc.get("signals", {}), values)
            changed = {
                k for k in values if doc.get("signals", {}).get(k) != updated.get(k)
            }
            doc["signals"] = updated
            doc["changes"] = sorted(set(doc.get("changes", [])) | changed)[:64]

    def control(self, user, group, key, op, plan=None):
        if group not in ("plans", "reminders"):
            raise ValueError("未知计划类型")
        with self.edit(user) as (doc, _):
            items = doc[group]
            if (
                op == "put"
                and group == "reminders"
                and plan
                and plan.kind == "reminder"
            ):
                if key != plan.key or (key not in items and len(items) >= 64):
                    raise ValueError("提醒标识不符或数量已满")
                items[key] = entry(plan, self.clock())
            elif op in ("enable", "disable") and group == "plans":
                if doc["enabled"] != (op == "enable"):
                    doc["events"].clear()
                    if op == "enable":
                        doc["resumed"] = self.clock()
                doc["enabled"] = op == "enable"
            elif key not in items:
                raise ValueError("没有找到该计划")
            elif op == "cancel":
                del items[key]
            elif op in ("pause", "resume"):
                items[key]["paused"] = op == "pause"
            else:
                raise ValueError("不支持的操作")
            if group == "plans":
                doc["epoch"] += 1
                for old in (doc["lease"] or {}).get("keys", []):
                    if old in items:
                        finish(items, old, "interrupted", doc, self.clock())
                doc["lease"] = None

    def drain(self, notify=None):
        """无需浏览器或模型。到期消息入箱与推进重复规则在同一个事务中。"""
        now = self.clock()
        with self.db.transaction() as db:
            users = db.execute(
                "SELECT user_id FROM agendas WHERE due<=to_timestamp(%s) ORDER BY due LIMIT 100",
                (now,),
            ).fetchall()
        for (user,) in users:
            with self.edit(user) as (doc, db):
                items = doc["reminders"]
                for key, task in list(items.items()):
                    due = task["due"]
                    if task["paused"] or due > now:
                        continue
                    if task["expires"] and now >= task["expires"]:
                        del items[key]
                        continue
                    db.execute(
                        "INSERT INTO deliveries VALUES (%s,%s,to_timestamp(%s),%s,%s,NULL) ON CONFLICT (id) DO NOTHING",
                        (task["token"], user, due, "reminder", task["spec"]["intent"]),
                    )
                    finish(items, key, "queued", doc, now)
                db.execute(
                    "DELETE FROM deliveries WHERE user_id=%s AND seen<to_timestamp(%s)",
                    (user, now - 7 * 86400),
                )
            if notify:
                notify(user)
        with self.db.transaction() as db:
            due = db.execute(
                "SELECT extract(epoch FROM MIN(due))::float8 FROM agendas"
            ).fetchone()[0]
        return max(0.1, min(30, due - now)) if due is not None else 30

    def inbox(self, user):
        with self.db.transaction() as db:
            rows = db.execute(
                "SELECT id,kind,extract(epoch FROM due)::float8,text FROM deliveries WHERE user_id=%s AND seen IS NULL "
                "ORDER BY due LIMIT 25",
                (user,),
            ).fetchall()
        return [
            {"id": i, "kind": k, "at": local(t).isoformat(), "text": s}
            for i, k, t, s in rows
        ]

    def dismiss(self, user, message_id):
        with self.db.transaction() as db:
            db.execute(
                "UPDATE deliveries SET seen=to_timestamp(%s) WHERE user_id=%s AND id=%s AND seen IS NULL",
                (self.clock(), user, message_id),
            )
