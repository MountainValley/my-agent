"""短事务领取与确认。事务之外才访问模型和浏览器。"""

import time
from uuid import uuid4

from my_agent.config import settings

from .models import Decision, Planning, Presence, environment
from .store import (
    AgendaStore,
    claim_decisions,
    decision_tasks,
    describe,
    finish,
    merge,
    record,
    release,
    revise,
)


def current(db, user, place, revision):
    row = db.execute(
        "SELECT pages -> -1 ->> 'id' FROM scene_archives WHERE user_id=%s AND revision=%s",
        (user, revision),
    ).fetchone()
    return row and row[0] == place


def offer_event(doc, kind, now, detail):
    # 同一事件只保留最新事实，最早的等待时间不动，避免连续变化导致饥饿。
    first = doc["events"].get(kind, {}).get("since", now)
    doc["events"][kind] = {"type": kind, "since": first, "detail": detail}


def budget(doc, now):
    calls = [t for t in doc["calls"] if t > now - 86400]
    return (
        now >= doc.get("quiet_until", 0)
        and (not calls or now - calls[-1] >= settings.autonomous_interval)
        and sum(t > now - 3600 for t in calls) < settings.autonomous_hourly
        and len(calls) < settings.autonomous_daily
    )


def resources(spec):
    return spec["resources"] or ["*"]


# 浏览器的检查间隔与空闲在线时间的落库间隔相互独立。
HEARTBEAT_CHECKPOINT = 300
RETURN_EVENT = "presence.returned"
RETURN_GRACE = 5
RETURN_WINDOW = 90


def advance(doc, now, place, revision, last_seen=None):
    """只在有人打开最新地点时结算。离线期不补演一连串视觉动作。"""
    saved = doc.get("observed")
    last = max(saved, last_seen or 0) if saved is not None else now
    # 暂停期间不制造返回事件，但仍要跳过这期间错过的短动作。
    long_absence = now - last >= 1800
    resumed = doc.pop("resumed", None)
    if resumed is not None:
        last = max(last, resumed)
    env = environment(now)
    changed = {k + ".changed" for k in doc.pop("changes", [])}
    # 进程异常退出时最后几次心跳可能尚未落库，保守估计离线时长。
    uncertain = last_seen is None and doc.get("observing")
    elapsed = now - last - (HEARTBEAT_CHECKPOINT if uncertain else 0)
    # 一次到来只属于当时的地点和版本。换场景或长时间忙碌后，不补发问候。
    arrival = doc["events"].get(RETURN_EVENT)
    if arrival and (
        now - arrival["since"] >= RETURN_WINDOW
        or arrival["detail"].get("place") != place
        or arrival["detail"].get("revision") != revision
    ):
        doc["events"].pop(RETURN_EVENT)
    if elapsed >= settings.autonomous_return_seconds:
        changed.add(RETURN_EVENT)
        offer_event(
            doc,
            RETURN_EVENT,
            now,
            {
                "elapsed": int(elapsed),
                "place": place,
                "revision": revision,
            },
        )
    before = environment(last)
    for key in ("hour", "date", "month"):
        if before[key] != env[key]:
            changed.add(key + ".changed")
    if "date.changed" in changed:
        offer_event(doc, "date.changed", now, env["date"])
    if (
        saved is None
        or resumed is not None
        or changed
        or now - saved >= HEARTBEAT_CHECKPOINT
    ):
        doc["observed"] = now
    plans = doc["plans"]
    lease = doc["lease"]
    if lease and lease["until"] <= now:
        # 无回执的活动不能确定是否执行过，只跳过该次，不要重复推进周期。
        release(doc, "unconfirmed", now)
        lease = None
    for key, task in list(plans.items()):
        spec = task["spec"]
        if lease and key in lease["keys"]:
            continue
        if task["expires"] <= now:
            del plans[key]
            record(doc, key, "expired", now)
            continue
        event = spec["trigger"].get("event")
        if event == RETURN_EVENT and (
            task["place"] != place or event not in doc["events"]
        ):
            if task["due"] is not None:
                finish(plans, key, "missed", doc, now)
            continue
        if task["paused"]:
            continue
        if task["due"] is None and event in changed:
            task["due"] = now
        due = task["due"]
        missed = due is not None and now > due + spec["ttl"]
        offline = (
            long_absence and due is not None and due < now and spec["kind"] == "action"
        )
        if offline or (missed and spec["kind"] != "state"):
            finish(plans, key, "missed", doc, now)
    doc["locks"] = {k: v for k, v in doc["locks"].items() if v > now}
    doc["events"] = {k: v for k, v in doc["events"].items() if now - v["since"] < 86400}


def candidates(doc, place, now):
    return sorted(
        (
            t
            for t in doc["plans"].values()
            if t["place"] == place
            and not t["paused"]
            and t["due"] is not None
            and t["due"] <= now
        ),
        key=lambda t: t["due"],
    )


def event_delay(doc, now):
    # 给用户先开口的机会。跨日和其他积压事件在同一次决策中处理。
    return min(
        (
            e["since"]
            + (
                RETURN_GRACE
                if e["type"] == RETURN_EVENT
                else settings.autonomous_merge_seconds
            )
            - now
            for e in doc["events"].values()
        ),
        default=float("inf"),
    )


class Agenda(AgendaStore):
    def __init__(self, database, clock=time.time):
        super().__init__(database, clock)
        self._seen = {}

    def disconnect(self, user):
        """最后一个连接离开时保存最后一次有效观测，不用断线时间冒充在线时间。"""
        if user not in self._seen:
            return
        with self.edit(user) as (doc, _):
            doc.pop("observing", None)
            last = self._seen.pop(user, 0)
            if last > doc.get("observed", 0):
                doc["observed"] = last

    def begin_turn(self, user):
        now = self.clock()
        with self.edit(user) as (doc, _):
            doc["epoch"] += 1
            doc["quiet_until"] = now + settings.autonomous_chat_cooldown
            doc["busy_until"] = now + 65
            release(doc, "interrupted", now)
            context = describe(doc, now)
            # 用户已经开口，即使后续存档没有回执，也不再追加一次返回互动。
            doc["events"].pop(RETURN_EVENT, None)
            return doc["epoch"], context

    def end_turn(self, user, epoch, *, receipt=None, planning=None, touched=()):
        now = self.clock()
        with self.edit(user) as (doc, db):
            if doc["epoch"] != epoch:
                return
            doc["busy_until"] = 0
            doc["quiet_until"] = now + settings.autonomous_chat_cooldown
            if not receipt:
                return
            place = receipt.get("place")
            if not place or not current(db, user, place, receipt.get("revision")):
                return
            doc["observed"] = now
            doc["events"].clear()
            touched = set(touched)
            for key, task in list(doc["plans"].items()):
                if task["place"] != place:
                    continue
                spec = task["spec"]
                if touched.intersection(spec["requires"]):
                    del doc["plans"][key]
                    record(doc, key, "superseded", now)
                elif spec["kind"] == "wake" and (
                    task["due"] is not None and task["due"] <= now
                ):
                    finish(doc["plans"], key, "merged", doc, now)
            if planning and doc["enabled"]:
                try:
                    revise(doc, Planning.model_validate(planning), place, now)
                except (ValueError, OverflowError):
                    record(doc, "planning", "invalid", now)

    def poll(self, user, place, revision):
        now = self.clock()
        with self.edit(user) as (doc, db):
            if not current(db, user, place, revision):
                return {"stale": True}
            if doc["enabled"]:
                advance(doc, now, place, revision, self._seen.get(user))
                doc["observing"] = True
                self._seen[user] = now
            delay = event_delay(doc, now)
            scheduled = [t["due"] - now for t in decision_tasks(doc)]
            ready = (
                doc["enabled"]
                and not doc["lease"]
                and now >= doc.get("busy_until", 0)
                and (
                    (not doc["locks"] and any(d <= 0 for d in scheduled))
                    or any(
                        t["spec"]["kind"] != "wake" or budget(doc, now)
                        for t in candidates(doc, place, now)
                    )
                    or (delay <= 0 and budget(doc, now))
                )
            )
            upcoming = [
                t["due"] - now
                for t in doc["plans"].values()
                if t["place"] == place and not t["paused"] and (t["due"] or 0) > now
            ]
            upcoming.extend(d for d in scheduled if d > 0)
            return {
                "environment": {**doc.get("signals", {}), **environment(now)},
                "world": doc["worlds"].get(place, {}),
                "enabled": doc["enabled"],
                "probe": ready,
                "delay": min([20, delay if delay > 0 else 20, *upcoming]),
            }

    def claim(self, user, screen: Presence):
        now = self.clock()
        with self.edit(user) as (doc, db):
            if (
                not doc["enabled"]
                or now < doc.get("busy_until", 0)
                or not current(db, user, screen.place, screen.revision)
            ):
                return
            advance(doc, now, screen.place, screen.revision, self._seen.get(user))
            doc["observed"] = now
            if doc["lease"]:
                return
            plans = doc["plans"]
            locks = doc["locks"]
            if not locks and (ticket := claim_decisions(doc, now, screen)):
                return ticket
            wakes = []
            item = None
            env = {**doc.get("signals", {}), **environment(now)}
            updates = []
            for task in candidates(doc, screen.place, now):
                spec = task["spec"]
                key = spec["key"]
                occupied = locks and (
                    "*" in locks
                    or "*" in resources(spec)
                    or set(locks).intersection(resources(spec))
                )
                compatible = (
                    not occupied
                    and set(spec["requires"]) <= set(screen.objects)
                    and all(env.get(k) == v for k, v in spec["when"].items())
                    and (spec["kind"] != "action" or spec["name"] in screen.activities)
                )
                if not compatible:
                    if spec["conflict"] != "defer":
                        if spec["conflict"] == "reconsider":
                            offer_event(doc, "conflict", now, spec["intent"])
                        finish(plans, key, "conflict", doc, now)
                    continue
                if spec["kind"] == "wake":
                    wakes.append(key)
                elif spec["kind"] == "state":
                    updates.append(spec)
                else:
                    item = spec
                    break
            if updates:
                # 已到期的状态是绝对值。按计划时间折叠同一地点的多次写入，
                # 只呈现最终结果，且在同一份回执之后再推进所有相关计划。
                keys = [s["key"] for s in updates]
                kind = "state"
                item = {
                    "kind": kind,
                    "args": {k: v for s in updates for k, v in s["args"].items()},
                    "times": {
                        k: plans[s["key"]]["due"] for s in updates for k in s["args"]
                    },
                    "resources": sorted({r for s in updates for r in resources(s)}),
                    "duration": max(s["duration"] for s in updates),
                }
            elif item:
                keys = [item["key"]]
                kind = item["kind"]
            else:
                if (
                    locks
                    or not budget(doc, now)
                    or (not wakes and event_delay(doc, now) > 0)
                ):
                    return
                # 先计费，再执行。超时、无效 JSON 和用户中断都不会返还额度。
                doc["calls"] = [t for t in doc["calls"] if t > now - 86400] + [now]
                keys, kind = wakes, "wake"
            doc["lease"] = {
                "id": uuid4().hex,
                "keys": keys,
                "until": now + 40,
                "stamp": screen.stamp(),
                "kind": kind,
            }
            context = describe(doc, now)
            returning = kind == "wake" and RETURN_EVENT in doc["events"]
            if kind == "wake":
                # 与扣额度、领取租约一起消费，断线不重试，也不误清推理期间新到的事件。
                doc["events"].clear()
            elif kind == "action" and item["trigger"].get("event") == RETURN_EVENT:
                # 已按助手预先安排的动作回应，无需再唤醒模型。
                doc["events"].pop(RETURN_EVENT, None)
            return dict(
                **doc["lease"],
                spec=item,
                returning=returning,
                live_reply=returning and screen.live_reply,
                context=context,
                world=doc["worlds"].get(screen.place, {}),
            )

    def prepare(self, user, ticket, screen: Presence, decision: Decision):
        """模型等待期间可能发生新对话、切换、取消。在下发和完成时各校验一次。"""
        now = self.clock()
        with self.edit(user) as (doc, db):
            if not self.valid(doc, db, user, ticket, screen, now):
                return
            kind = ticket["kind"]
            spec = ticket["spec"] or {}
            required = set()
            for key in ticket["keys"]:
                task = doc["plans"][key]
                if task["expires"] <= now:
                    return
                required.update(task["spec"]["requires"])
            cmd = {
                "id": ticket["id"],
                **screen.stamp(),
                "kind": kind,
                "requires": sorted(required),
            }
            if kind == "state":
                cmd["world"] = merge(doc["worlds"].get(screen.place, {}), spec["args"])
            else:
                action = spec.get("name") or decision.action
                if action and action not in screen.activities:
                    raise ValueError("未授权的活动")
                cmd.update(action=action, args=spec.get("args", decision.args))
                if ticket["live_reply"] and decision.answer:
                    cmd["answer"] = decision.answer
            return cmd

    def pending(self, user, ticket):
        """后台任务可能在队列中被取消或抢占，发起推理前先核对。"""
        lease = self.read(user)["lease"]
        return bool(lease and lease["id"] == ticket["id"] and lease["until"] > self.clock())

    @staticmethod
    def valid(doc, db, user, ticket, screen, now):
        lease = doc["lease"]
        if not lease or lease["id"] != ticket["id"] or lease["until"] <= now:
            return False
        if screen is None:
            return lease["stamp"] is None and bool(lease.get("scheduled"))
        if lease["stamp"] != screen.stamp() or not current(db, user, screen.place, screen.revision):
            return False
        env = {**doc.get("signals", {}), **environment(now)}
        return all(
            (task := doc["plans"].get(key))
            and task["expires"] > now
            and all(env.get(k) == v for k, v in task["spec"]["when"].items())
            for key in ticket["keys"]
        )

    def confirm(self, user, ticket, screen, decision, ok):
        now = self.clock()
        with self.edit(user) as (doc, db):
            if not doc["lease"] or doc["lease"]["id"] != ticket["id"]:
                return False
            ok = ok and self.valid(doc, db, user, ticket, screen, now)
            spec = ticket["spec"]
            release(doc, "done" if ok else "interrupted", now)
            if not ok:
                return False
            if spec:
                if spec["kind"] == "state":
                    doc["worlds"][screen.place] = merge(
                        doc["worlds"].get(screen.place, {}), spec["args"]
                    )
                    # 被条件挡住的旧计划即使稍后解锁，也不能回写已经更新的字段。
                    for key, delayed in list(doc["plans"].items()):
                        pending = delayed["spec"]
                        if (
                            pending["kind"] == "state"
                            and delayed["place"] == screen.place
                            and delayed["due"] is not None
                            and any(
                                spec["times"].get(k, -1) >= delayed["due"]
                                for k in pending["args"]
                            )
                        ):
                            finish(doc["plans"], key, "superseded", doc, now)
                for resource in resources(spec):
                    doc["locks"][resource] = now + spec["duration"]
            else:
                try:
                    if screen:
                        revise(doc, decision.planning, screen.place, now)
                    else:
                        doc["life"] = merge(doc["life"], decision.planning.life)
                except (ValueError, OverflowError):
                    record(doc, "planning", "invalid", now)
                if decision.answer:
                    doc["messages"] = (
                        doc.get("messages", []) + [{"at": now, "sent": decision.answer}]
                    )[-3:]
                    if not ticket["live_reply"]:
                        db.execute(
                            "INSERT INTO deliveries VALUES (%s,%s,to_timestamp(%s),%s,%s,NULL)",
                            (ticket["id"], user, now, "assistant", decision.answer),
                        )
            return True
