"""计划只描述时间、条件和效果。具体活动由所在场景提供。"""

import math
from datetime import datetime, time, timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from my_agent.config import settings

Key = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[\w.:-]+$")]
Short = Annotated[str, Field(min_length=1, max_length=240)]


def local(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, ZoneInfo(settings.timezone))


def environment(ts: float) -> dict:
    dt = local(ts)
    return {
        "timezone": settings.timezone,
        "datetime": dt.isoformat(timespec="seconds"),
        "date": dt.date().isoformat(),
        "weekday": dt.isoweekday(),
        "month": dt.month,
        "hour": dt.hour,
        "minute": dt.minute,
    }


class Strict(BaseModel):
    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, allow_inf_nan=False
    )


class Trigger(Strict):
    at: datetime | None = None
    after_seconds: int | None = Field(default=None, ge=1, le=366 * 86400)
    every_seconds: int | None = Field(default=None, ge=60, le=366 * 86400)
    daily: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    weekdays: list[Annotated[int, Field(ge=1, le=7)]] = Field(
        default_factory=list, max_length=7
    )
    event: Key | None = None

    @model_validator(mode="after")
    def one_clock(self):
        if (
            sum(
                x is not None
                for x in (self.at, self.after_seconds, self.daily, self.event)
            )
            != 1
        ):
            raise ValueError("请选择一种触发时间")
        if self.weekdays and not self.daily:
            raise ValueError("weekdays 需要 daily")
        if self.every_seconds and (self.daily or self.event):
            raise ValueError("间隔重复需要 at 或 after_seconds")
        return self

    def next_time(self, now: float, previous: float | None = None) -> float | None:
        """离线错过多次只生成一次交付，重复间隔仍锚定原计划。"""
        if self.event:
            return None
        if self.daily:
            today = local(now)
            for days in range(8):
                date = today.date() + timedelta(days=days)
                if self.weekdays and date.isoweekday() not in self.weekdays:
                    continue
                when = datetime.combine(
                    date, time.fromisoformat(self.daily), today.tzinfo
                )
                if when.timestamp() > now:
                    return when.timestamp()
        if previous is not None:
            step = self.every_seconds
            if not step:
                return None
            return previous + max(1, math.floor((now - previous) / step) + 1) * step
        if self.at:
            when = self.at
            if not when.tzinfo:
                when = when.replace(tzinfo=local(now).tzinfo)
            return when.timestamp()
        return now + self.after_seconds


class Plan(Strict):
    key: Key
    intent: Short
    trigger: Trigger
    kind: Literal["action", "state", "wake", "reminder", "decision"]
    request: str | None = Field(default=None, max_length=500)
    confirmation: str | None = Field(default=None, max_length=12000)
    name: Key | None = None
    args: dict[Key, JsonValue] = Field(default_factory=dict, max_length=20)
    requires: list[Key] = Field(default_factory=list, max_length=12)
    resources: list[Key] = Field(default_factory=list, max_length=8)
    duration: int = Field(default=0, ge=0, le=3600)
    ttl: int = Field(default=600, ge=1, le=86400)
    conflict: Literal["defer", "skip", "reconsider"] = "defer"
    when: dict[Key, int | str | bool] = Field(default_factory=dict, max_length=6)
    expires_at: datetime | None = None

    @model_validator(mode="after")
    def check(self):
        if self.kind == "action" and not self.name:
            raise ValueError("缺少活动名称")
        if self.kind == "state" and not self.args:
            raise ValueError("缺少状态修改")
        if self.kind in ("reminder", "decision") and (
            self.trigger.event or self.when or self.requires
        ):
            raise ValueError("用户定时任务需要明确触发时间")
        if len(self.model_dump_json()) > 3000:
            raise ValueError("计划过大")
        return self


class Planning(Strict):
    plans: list[Plan] = Field(default_factory=list, max_length=8)
    cancel: list[Key] = Field(default_factory=list, max_length=16)
    life: dict[Key, JsonValue] = Field(default_factory=dict, max_length=16)

    @model_validator(mode="after")
    def check(self):
        if any(p.kind in ("reminder", "decision") for p in self.plans):
            raise ValueError("自主计划不能创建用户委托")
        if len({p.key for p in self.plans}) != len(self.plans):
            raise ValueError("同次计划的 key 不能重复")
        if len(self.model_dump_json()) > 12000:
            raise ValueError("计划过大")
        return self


class Decision(Strict):
    delivery: Literal["inbox", "scene"] = "inbox"
    answer: Short | None = None
    action: Key | None = None
    args: dict[Key, JsonValue] = Field(default_factory=dict, max_length=20)
    planning: Planning = Field(default_factory=Planning)


class Presence(Strict):
    live_reply: bool = False
    place: Key
    revision: int = Field(ge=1)
    version: Key
    generation: int = Field(ge=0)
    summary: str = Field(default="", max_length=6000)
    objects: list[str] = Field(default_factory=list, max_length=128)
    activities: dict[Key, str] = Field(default_factory=dict, max_length=32)

    def stamp(self):
        return self.model_dump(include={"place", "revision", "version", "generation"})
