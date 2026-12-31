"""按轮保存调试信息。仅供调试台读取，不回放到对话上下文。"""

import json
import logging
import time
import zlib
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from psycopg.rows import dict_row

from my_agent.config import settings
from my_agent.database import Database, local_time

logger = logging.getLogger(__name__)
Source = Literal["chat", "scene", "opening", "autonomy", "scheduled", "history"]


def trace_completion(trace: list[dict], create, **kwargs):
    """在调用前冻结请求。后续场景重试和短期记忆清理都会修改 messages。"""
    entry = {
        "type": "llm",
        "model": kwargs["model"],
        "messages": deepcopy(kwargs["messages"]),
        "tool_calls": [],
    }
    trace.append(entry)
    start = time.perf_counter()
    try:
        response = create(**kwargs)
    finally:
        entry["duration_ms"] = round((time.perf_counter() - start) * 1000, 1)
    choice = response.choices[0]
    message = choice.message
    usage = getattr(response, "usage", None)
    entry.update(
        content=message.content,
        tool_calls=[
            {"id": c.id, "name": c.function.name, "arguments": c.function.arguments}
            for c in getattr(message, "tool_calls", None) or []
        ],
        finish_reason=getattr(choice, "finish_reason", None),
        usage={
            k: getattr(usage, k, None)
            for k in ("prompt_tokens", "completion_tokens", "total_tokens")
        }
        if usage
        else None,
    )
    return response


@dataclass
class DebugRun:
    user_id: str
    source: Source
    message: str | None
    created_at: str = field(
        default_factory=lambda: datetime.now(ZoneInfo(settings.timezone)).isoformat(timespec="seconds")
    )
    started: float = field(default_factory=time.perf_counter)
    trace: list[dict] = field(default_factory=list)
    answer: str | None = None
    status: str = "ok"
    turn_id: int | None = None
    id: int | None = None

    def fail(self, exc: Exception):
        self.status = "error"
        # SDK 异常文本可能含请求头、地址等敏感信息。
        self.trace.append({"type": "error", "name": type(exc).__name__})

    @contextmanager
    def followup(self, stage: str):
        """隔离交付后的独立写入。第三方异常种类不固定，禁止向前端泄露异常原文。"""
        try:
            yield
        except Exception as exc:  # noqa: BLE001 - 已经交付，不能让客户端重做动作
            if self.status == "ok":
                self.status = "degraded"
            name = type(exc).__name__
            self.trace.append({"type": "warning", "stage": stage, "name": name})
            logger.warning("本轮后续处理未完成，阶段=%s，类型=%s", stage, name)

    def save(self, short_term):
        log = getattr(short_term, "debug", None)
        if log is None:
            return
        try:
            self.id = log.append(self)
        except Exception:
            # 调试存储不可用时，仍然交付原回答，或让原异常正常传播。
            logger.exception("保存调试记录失败")


def _history(turn: list, item: dict, detail: bool):
    """旧版只保存精简过的对话，无法还原来源、完整模型输入或耗时。"""
    item["message"] = next(
        (m.get("content") for m in turn if m.get("role") == "user"), None
    )
    for msg in reversed(turn):
        if msg.get("role") != "assistant":
            continue
        item["answer"] = msg.get("content")
        for call in reversed(msg.get("tool_calls") or []):
            fn = call.get("function") or {}
            if fn.get("name") == "respond_to_user":
                try:
                    args = json.loads(fn["arguments"])
                    item["answer"] = args.get("answer")
                    item["candidates"] = len(args.get("memory_save") or [])
                except (KeyError, TypeError, ValueError, AttributeError):
                    pass
                break
        break
    if detail:
        item["trace"] = [{"type": "history", "messages": turn}]


def _search_counts(item: dict, has_prefetch: bool) -> None:
    """按查询条数区分来源。一个 search_memory 调用可能含多条查询。"""
    total = item["searches"]
    if total is None:
        return
    if item.get("trace"):
        automatic = sum(t["type"] == "search" and bool(t.get("prefetch")) for t in item["trace"])
    elif not total or item["source"] == "chat":
        automatic = 0
    elif item["source"] in ("opening", "scheduled", "autonomy"):
        automatic = total
    elif has_prefetch:
        automatic = 1
    else:
        # 缺少预检索回执的旧场景只报合计，展开后用原轨迹核实。
        return
    item.update(prefetches=automatic, active_searches=total - automatic)


class DebugLog:
    def __init__(self, database: Database):
        self.db = database

    def append(self, run: DebugRun) -> int:
        elapsed = round((time.perf_counter() - run.started) * 1000)
        save = next((t for t in reversed(run.trace)
                     if t["type"] == "save" and t.get("confirmed", True)), None)
        trace = zlib.compress(
            json.dumps(run.trace, ensure_ascii=False).encode(), level=3
        )
        with self.db.transaction(timeout=0.5) as db:
            db.execute("SET LOCAL lock_timeout = '500ms'")
            cur = db.execute(
                """
                INSERT INTO debug_runs
                (user_id,source,created_at,status,turn_id,duration_ms,message,answer,
                 llm,searches,written,skipped,trace)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
            """,
                (
                    run.user_id,
                    run.source,
                    run.created_at,
                    run.status,
                    run.turn_id,
                    elapsed,
                    run.message,
                    run.answer,
                    sum(t["type"] == "llm" for t in run.trace),
                    sum(t["type"] == "search" for t in run.trace),
                    len(save["written"]) if save else None,
                    len(save["skipped"]) if save else None,
                    trace,
                ),
            )
            return cur.fetchone()[0]

    def _read(
        self,
        user_id: str,
        *,
        run_id=None,
        source=None,
        before=None,
        after=None,
        limit=1,
    ):
        detail = run_id is not None
        # 列表不读取压缩的调用详情，旧记录只在当页解析。
        sql = """
            SELECT d.id,t.id AS turn_id,d.source,d.created_at,d.status,d.duration_ms,d.message,d.answer,
                   d.llm,d.searches,COALESCE(d.written,s.written) AS written,
                   COALESCE(d.skipped,s.skipped) AS skipped,
                   CASE WHEN d.source='history' THEN t.messages END AS messages,
                   t.prefetch IS NOT NULL AS has_prefetch
        """
        if detail:
            sql += ",d.trace"
        sql += """
            FROM debug_runs d LEFT JOIN chat_turns t
              ON t.id=d.turn_id AND t.user_id=d.user_id
            LEFT JOIN turn_memory_stats s ON s.turn_id=t.id
            WHERE d.user_id=%s
        """
        args = [user_id]
        for clause, value in (
            ("d.id=%s", run_id),
            ("d.source=%s", source),
            ("d.id<%s", before),
            ("d.id>%s", after),
        ):
            if value is not None:
                sql += " AND " + clause
                args.append(value)
        sql += " ORDER BY d.id " + ("ASC" if after is not None else "DESC") + " LIMIT %s"
        with self.db.transaction() as db:
            db.row_factory = dict_row
            rows = db.execute(sql, [*args, limit]).fetchall()
        items = []
        for row in rows:
            item = row
            item["created_at"] = local_time(row["created_at"])
            has_prefetch = item.pop("has_prefetch")
            if messages := item.pop("messages"):
                _history(messages, item, detail)
            elif detail:
                raw = item["trace"]
                item["trace"] = json.loads(zlib.decompress(raw)) if raw else []
                if raw is None:
                    item["trace_expired"] = True
            _search_counts(item, has_prefetch)
            items.append(item)
        return items

    def page(self, user_id: str, *, source=None, before=None, after=None, limit=20):
        items = self._read(
            user_id, source=source, before=before, after=after, limit=limit + 1
        )
        return {"items": items[:limit], "has_more": len(items) > limit}

    def detail(self, user_id: str, run_id: int):
        items = self._read(user_id, run_id=run_id)
        if not items:
            return None
        item = items[0]
        # 原轨迹不变。按首次投递标识补充查看详情时的状态，计划到期无需调用模型。
        tokens = [t["token"] for t in item["trace"] if t["type"] == "schedule"
                  and t.get("kind") == "reminder" and t.get("token")]
        if tokens:
            with self.db.transaction() as db:
                rows = db.execute(
                    """SELECT d.id,d.due,d.seen,
                       (SELECT r FROM jsonb_array_elements(a.data->'notifications') r
                        WHERE r->>'id'=d.id LIMIT 1)
                       FROM deliveries d LEFT JOIN agendas a ON a.user_id=d.user_id
                       WHERE d.user_id=%s AND d.id=ANY(%s)""", (user_id, tokens)
                ).fetchall()
            item["deliveries"] = [
                {"id": key, "due": local_time(due), "seen": local_time(seen) if seen else None,
                 "browser": browser} for key, due, seen, browser in rows
            ]
        return item
