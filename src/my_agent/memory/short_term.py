"""短期记忆：保存最近对话轮次的完整 messages 序列。"""

import json

from psycopg.types.json import Jsonb

from my_agent.config import settings
from my_agent.database import Database, local_time
from my_agent.debug_log import DebugLog


def _replies(messages):
    for message in messages:
        for call in message.get("tool_calls") or []:
            fn = call["function"]
            if fn["name"] == "respond_to_user":
                yield call


def recent_answers(messages):
    for call in _replies(messages):
        yield json.loads(call["function"]["arguments"]).get("answer", "")


def _attach_receipt(messages, prefetch, results, written, skipped):
    """仅给本轮最终回答附加回执，历史中的其他工具调用保持原样。"""
    call = next(_replies(reversed(messages)), None)
    if not call:
        return
    fn = call["function"]
    args = json.loads(fn["arguments"])
    info = {"prefetch": prefetch} if prefetch else {}
    if args.get("memory_save"):
        if written is None:
            info["unconfirmed"] = args.pop("memory_save")
            fn["arguments"] = json.dumps(args, ensure_ascii=False)
        else:
            info["writes"] = results if results is not None else {"written": written, "skipped": skipped}
    if not info:
        return
    receipt = messages[-1]
    if receipt.get("tool_call_id") == call["id"]:
        info["delivery"] = receipt["content"]
    else:
        # 只有候选、无交付回执的旧记录，不推断当时的交付状态。
        receipt = {"role": "tool", "tool_call_id": call["id"]}
        messages.append(receipt)
    receipt["content"] = json.dumps(info, ensure_ascii=False, separators=(",", ":"))


class ShortTermMemory:
    def __init__(self, database: Database):
        self.db = database
        self.debug = DebugLog(database)

    def save_turn(self, user_id: str, messages: list[dict], *, prefetch=None) -> int:
        """保存一个完整对话轮次的 messages 序列，返回 turn id。"""
        with self.db.transaction() as conn:
            return conn.execute(
                "INSERT INTO chat_turns (user_id, messages, prefetch) VALUES (%s, %s, %s) RETURNING id",
                (user_id, Jsonb(messages), Jsonb(prefetch) if prefetch else None),
            ).fetchone()[0]

    def scene_work(self, user_id: str, place: str, available: list[dict]) -> dict:
        """与本轮历史一起保存进度。只取同账号、同地点最近的快照，空快照表示已结束。"""
        with self.db.transaction() as db:
            row = db.execute(
                """SELECT messages->0->'scene_work'->'pending' FROM chat_turns
                   WHERE user_id=%s AND messages->0->'scene_work'->>'place'=%s
                     -- 旧版本把单独调度的 work=new 记成无页面证据的空任务。
                     -- 只忽略这种快照，显式取消的 {} 仍是结束标记。
                     AND NOT (
                       messages->0->'scene_work'->'pending' =
                         jsonb_build_object('apps','[]'::jsonb,'request',left(messages->0->>'content',1200))
                       AND messages @> '[{"tool_calls":[{"function":{"name":"schedule"}}]}]'::jsonb
                     )
                   ORDER BY id DESC LIMIT 1""", (user_id, place),
            ).fetchone()
            if row or not available:
                return row[0] if row else {}
            # 老记录没有地点元数据。仅在当前账号仍有访问权且尚未挂载时，
            # 提供原委托作为目录线索，不能由此自动切换绑定或重放发布。
            rows = db.execute(
                """SELECT messages->0->>'content', messages->-1->>'content' FROM chat_turns
                   WHERE user_id=%s AND messages->-1->>'role'='tool'
                     AND messages->0->>'role'='user' AND NOT (messages->0 ? 'scene_work')
                   ORDER BY id DESC LIMIT 64""",
                (user_id,),
            ).fetchall()
        for request, receipt in rows:
            if not request or not receipt:
                continue
            try:
                entries = json.loads(receipt[receipt.rindex("[{"):])
            except ValueError:
                continue
            for entry in entries:
                if isinstance(entry, dict) and entry.get("op") == "publish" and entry.get("binding") in available:
                    return {"request": request[:1200], "apps": [entry["binding"]], "legacy": True}
        return {}

    def record_writes(self, turn_id: int, written: int, skipped: int, results=None) -> None:
        """候选原文在消息里，回执按相同顺序保存处理状态和记忆 ID。"""
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO turn_memory_stats(turn_id,written,skipped,results) VALUES (%s,%s,%s,%s)",
                (turn_id, written, skipped, Jsonb(results) if results is not None else None),
            )

    def _recent_turns(self, user_id: str, limit: int):
        with self.db.transaction() as conn:
            return conn.execute(
                """SELECT t.created_at,t.messages,s.written,s.skipped,t.prefetch,s.results
                   FROM chat_turns t LEFT JOIN turn_memory_stats s ON s.turn_id=t.id
                   WHERE t.user_id=%s ORDER BY t.id DESC LIMIT %s""",
                (user_id, limit),
            ).fetchall()

    def has_recent_answer(self, user_id: str, answer: str) -> bool:
        """恢复场景时核对台词是否仍在模型能看到的历史范围内。"""
        return any(
            answer in recent_answers(messages)
            for _, messages, *_ in self._recent_turns(user_id, settings.short_term_limit)
        )

    def recent_writes(self, user_id: str):
        for at, messages, written, skipped, *_ in self._recent_turns(user_id, 6):
            call = next(_replies(reversed(messages)), None)
            args = json.loads(call["function"]["arguments"]) if call else {}
            yield local_time(at), args.get("memory_save", []), written, skipped

    def recent_dialogue(self, user_id: str) -> list[dict]:
        """定时决策只读带时间的对话正文，避免工具记录挤掉更早的用户信息。"""
        with self.db.transaction() as conn:
            rows = conn.execute(
                """SELECT created_at, messages->0->>'content',
                          messages->(CASE WHEN messages->-1->>'role'='tool' THEN -2 ELSE -1 END)
                   FROM chat_turns WHERE user_id=%s AND messages->0->>'role'='user'
                   ORDER BY id DESC LIMIT 32""", (user_id,)
            ).fetchall()
        dialogue = []
        remaining = 16000
        for at, text, reply in rows:
            if not text:
                continue
            # 常规轮次结尾依次为 respond_to_user 和对应回执。
            answer = next(recent_answers([reply]), "") if reply else ""
            if dialogue and len(text) + len(answer) > remaining:
                break
            text = text[:remaining]
            answer = answer[:remaining - len(text)]
            dialogue.append({"at": local_time(at), "user": text, "assistant": answer})
            remaining -= len(text) + len(answer)
        return dialogue[::-1]

    def get_recent_messages(
        self, user_id: str, limit: int | None = None, *, dated: bool = False
    ) -> list[dict]:
        """回放最近 N 个对话轮次的全部 messages（按时间顺序拼接）。"""
        return self.recent_context(user_id, limit, dated=dated)[0]

    def recent_context(
        self, user_id: str, limit: int | None = None, *, dated: bool = True
    ) -> tuple[list[dict], tuple[str, ...]]:
        """同一次读取提供模型历史和用户原话。仅取每轮开头的真实输入，排除时间前缀与合成上下文。"""
        rows = self._recent_turns(user_id, limit or settings.short_term_limit)
        out: list[dict] = []
        originals = []
        for at, messages, written, skipped, prefetch, results in reversed(rows):
            if messages:
                messages[0].pop("scene_work", None)
            if messages and messages[0].get("role") == "user" and isinstance(messages[0].get("content"), str):
                originals.append(messages[0]["content"])
            if dated:
                for message in messages:
                    if message.get("role") == "user" and isinstance(
                        message.get("content"), str
                    ):
                        message["content"] = f"[{local_time(at)}] {message['content']}"
            _attach_receipt(messages, prefetch, results, written, skipped)
            out.extend(messages)
        return out, tuple(originals)
