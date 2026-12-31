"""提醒由服务端计时，现场活动只在可见的浏览器中协商执行。"""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from typing import Literal
from urllib.parse import urlsplit

from fastapi import (
    APIRouter,
    HTTPException,
    Query,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from openai import OpenAIError
from pydantic import Field, ValidationError

from my_agent.debug_log import DebugRun

from .model import reflect
from .models import Decision, Key, Presence, Strict

log = logging.getLogger(__name__)


class Control(Strict):
    group: Literal["reminders", "plans", "inbox"]
    key: Key
    op: Literal["pause", "resume", "cancel", "enable", "disable", "dismiss"]


class Poll(Strict):
    place: Key | None = None
    revision: int = Field(default=0, ge=0, le=2**53 - 1)


class NotificationReceipt(Strict):
    group: Literal["notification"]
    key: Key
    op: Literal["requested", "shown", "failed"]


class Service:
    def __init__(self, get_agent):
        self.agent = get_agent
        self.watchers = {}
        self.router = APIRouter()
        self.router.add_api_route("/scene/agenda", self.view, methods=["GET"])
        self.router.add_api_route("/scene/agenda", self.control, methods=["POST"])
        self.router.add_api_websocket_route("/scene/events", self.connect)

    @asynccontextmanager
    async def lifespan(self, app):
        agenda = self.agent().agenda
        if not agenda:
            yield
            return
        loop = asyncio.get_running_loop()
        changed = asyncio.Event()
        agenda.changed = lambda: loop.call_soon_threadsafe(changed.set)
        jobs = asyncio.Queue()

        async def decide():
            while True:
                user, ticket = await jobs.get()
                try:
                    await self.run(None, user, None, ticket=ticket)
                except Exception:
                    log.exception("定时决策失败")

        async def worker():
            while True:
                changed.clear()
                ready = []
                try:
                    delay = await asyncio.to_thread(
                        agenda.drain,
                        lambda user: loop.call_soon_threadsafe(self.notify, user),
                        ready.append,
                    )
                except Exception:
                    log.exception("处理到期计划失败")
                    delay = 5
                for job in ready:
                    jobs.put_nowait(job)
                with suppress(TimeoutError):
                    await asyncio.wait_for(changed.wait(), delay)

        # 模型推理不占用计时线程，也不阻塞固定通知的入箱。
        tasks = [asyncio.create_task(worker()), asyncio.create_task(decide()), asyncio.create_task(decide())]
        try:
            yield
        finally:
            agenda.changed = lambda: None
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def notify(self, user):
        for event in self.watchers.get(user, ()):
            event.set()

    def view(
        self, response: Response, user_id: str = Query(min_length=1, max_length=128)
    ):
        response.headers["Cache-Control"] = "no-store"
        agenda = self.agent().agenda
        data = agenda.view(user_id)
        return {k: data[k] for k in ("plans", "reminders", "enabled")}

    async def control(
        self, command: Control | NotificationReceipt, user_id: str = Query(min_length=1, max_length=128)
    ):
        agenda = self.agent().agenda
        try:
            if isinstance(command, NotificationReceipt):
                await asyncio.to_thread(agenda.notification, user_id, command.key, command.op)
                return {"ok": True}
            if command.group == "inbox" and command.op == "dismiss":
                await asyncio.to_thread(agenda.dismiss, user_id, command.key)
            else:
                await asyncio.to_thread(
                    agenda.control, user_id, command.group, command.key, command.op
                )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        self.notify(user_id)
        return {"ok": True}

    async def connect(
        self, socket: WebSocket, user_id: str = Query(min_length=1, max_length=128)
    ):
        origin = socket.headers.get("origin")
        if origin and urlsplit(origin).netloc != socket.headers.get("host"):
            await socket.close(code=1008)
            return
        await socket.accept()
        event = asyncio.Event()
        self.watchers.setdefault(user_id, set()).add(event)
        agenda = self.agent().agenda

        async def inbox():
            while True:
                event.clear()
                items = await asyncio.to_thread(agenda.inbox, user_id)
                await socket.send_json({"type": "inbox", "items": items})
                await event.wait()

        pushes = asyncio.create_task(inbox())
        try:
            while True:
                query = Poll.model_validate(await socket.receive_json())
                if query.place:
                    sync = await asyncio.to_thread(
                        agenda.poll, user_id, query.place, query.revision
                    )
                else:
                    sync = {}
                await socket.send_json({"type": "sync", **sync})
                if sync.get("probe"):
                    raw = await asyncio.wait_for(socket.receive_json(), 6)
                    if raw:
                        await self.run(socket, user_id, Presence.model_validate(raw))
                    await socket.send_json({"type": "settled"})
        except WebSocketDisconnect:
            pass
        except (ValidationError, ValueError, TimeoutError):
            await socket.close(code=1008)
        finally:
            self.watchers[user_id].discard(event)
            pushes.cancel()
            if not self.watchers[user_id]:
                del self.watchers[user_id]
                await asyncio.to_thread(agenda.disconnect, user_id)
            with suppress(asyncio.CancelledError, WebSocketDisconnect):
                await pushes

    async def run(self, socket, user, screen, *, ticket=None):
        agent = self.agent()
        agenda = agent.agenda
        if ticket is None:
            ticket = await asyncio.to_thread(agenda.claim, user, screen)
        elif not await asyncio.to_thread(agenda.pending, user, ticket):
            return
        if not ticket:
            return
        scheduled = ticket.get("scheduled")
        run = DebugRun(user, "scheduled" if scheduled else "autonomy", None)
        run.trace.append(
            {
                "type": "trigger",
                "kind": ticket["kind"],
                "keys": scheduled or ticket["keys"],
                "online": screen is not None,
                "scheduled": bool(scheduled),
                "events": ticket["context"]["pending"],
            }
        )
        ok = False
        decision = Decision()
        try:
            if ticket["kind"] == "wake":
                decision = await asyncio.to_thread(reflect, agent, run, screen, ticket)
                if scheduled and decision.answer and any(
                    sent["text"].strip() == decision.answer.strip()
                    for sent in ticket["context"].get("fixed_deliveries", [])
                ):
                    run.trace.append({"type": "fallback", "reason": "相同固定提醒已入箱，省略重复台词"})
                    decision = decision.model_copy(update={"answer": None})
            if screen is None:
                # 无浏览器时仍需走同一个租约确认，不能伪造页面执行回执。
                ok = True
                return
            if scheduled:
                ticket["live_reply"] = screen.live_reply and decision.delivery == "scene"
            cmd = await asyncio.to_thread(
                agenda.prepare, user, ticket, screen, decision
            )
            if cmd:
                run.trace.append({"type": "execute", "command": cmd})
                await socket.send_json({"type": "execute", **cmd})
                ack = await asyncio.wait_for(socket.receive_json(), 12)
                ok = (
                    ack == {"id": ticket["id"], "ok": True, **screen.stamp()}
                    and ack["ok"] is True
                )
        except Exception as exc:
            run.fail(exc)
            if not isinstance(
                exc, (OpenAIError, ValueError, TimeoutError, IndexError, TypeError)
            ):
                raise
            log.warning("放弃本次自主活动 %s", type(exc).__name__)
        finally:
            try:
                accepted = await asyncio.to_thread(
                    agenda.confirm, user, ticket, screen, decision, ok
                )
                run.trace.append(
                    {"type": "confirm", "browser_ok": ok if screen else None, "accepted": accepted}
                )
                if accepted:
                    run.answer = decision.answer
                    if decision.answer and not ticket["live_reply"]:
                        self.notify(user)
                elif run.status != "error":
                    run.status = "incomplete"
            except Exception as exc:
                run.fail(exc)
                raise
            finally:
                await asyncio.to_thread(run.save, agent.short_term)
