import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import (
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi import Path as PathParam
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError
from qdrant_client.http.exceptions import ApiException

from my_agent.action_code import inactive_definitions, restricted_definitions
from my_agent.agent import Agent
from my_agent.debug_log import Source
from my_agent.scene import SceneRequest
from my_agent.scene_archive import SceneArchive, ScenePatch, SceneSave
from my_agent.scheduler.transport import Service
from my_agent.workspace.models import Invocation
from my_agent.workspace.store import WorkspaceError

agent = Agent()
archive = SceneArchive(agent.db)
schedules = Service(lambda: agent)


@asynccontextmanager
async def lifespan(app):
    try:
        async with schedules.lifespan(app):
            yield
    finally:
        agent.db.pool.close()


app = FastAPI(lifespan=lifespan)
app.include_router(schedules.router)
STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount(
    "/scene-assets", StaticFiles(directory=STATIC_DIR / "scene"), name="scene-assets"
)


class ChatRequest(BaseModel):
    user_id: str
    message: str
    submission_id: UUID | None = None


class ChatResponse(BaseModel):
    answer: str
    trace: list[dict]
    turn_id: int | None


@app.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest, response: Response) -> ChatResponse:
    run = agent.chat_run(req.user_id, req.message, submission_id=req.submission_id)
    if run.id is not None:
        response.headers["X-Debug-Run-Id"] = str(run.id)
    return ChatResponse(answer=run.answer, trace=run.trace, turn_id=run.turn_id)


@app.get("/debug/runs")
def debug_runs(
    response: Response, user_id: str = Query(min_length=1, max_length=128),
    source: Source | None = None, limit: int = Query(default=20, ge=1, le=50),
    before: int | None = Query(default=None, gt=0, le=2**63 - 1),
    after: int | None = Query(default=None, ge=0, le=2**63 - 1),
):
    response.headers["Cache-Control"] = "no-store"
    if before is not None and after is not None:
        raise HTTPException(422, "请选择一个翻页方向")
    return agent.short_term.debug.page(
        user_id, source=source, limit=limit, before=before, after=after
    )


@app.get("/debug/runs/{run_id}")
def debug_detail(
    response: Response, run_id: int = PathParam(gt=0, le=2**63 - 1),
    user_id: str = Query(min_length=1, max_length=128),
):
    response.headers["Cache-Control"] = "no-store"
    item = agent.short_term.debug.detail(user_id, run_id)
    if item is None:
        raise HTTPException(404, "未找到调试记录")
    return item


@app.get("/scene", response_class=HTMLResponse)
def scene_page() -> HTMLResponse:
    return HTMLResponse(
        (STATIC_DIR / "scene.html").read_text(encoding="utf-8"),
        headers={
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "frame-src 'none'; object-src 'none'; base-uri 'none'",
        },
    )


@app.post("/workspace/invoke")
def invoke_operation(
    call: Invocation, request: Request, response: Response,
    user_id: str = Query(min_length=1, max_length=128),
):
    origin = request.headers.get("origin")
    mode = request.headers.get("x-scene-request")
    if mode not in ("read", "action") or (
        origin is not None and origin != str(request.base_url).rstrip("/")
    ):
        raise HTTPException(403, "请通过场景宿主调用")
    if agent.workspaces is None:
        raise HTTPException(503, "未启用工作区")
    response.headers["Cache-Control"] = "no-store"
    try:
        return agent.workspaces.invoke(user_id, call, allow_write=mode == "action")
    except ValueError as exc:
        if isinstance(exc, WorkspaceError) and exc.code == "authorization":
            raise HTTPException(403, "请在当前页面直接操作后再写入") from exc
        raise HTTPException(409, str(exc)) from exc


@app.get("/scene/state")
def load_scene(response: Response, user_id: str = Query(min_length=1, max_length=128)):
    response.headers["Cache-Control"] = "no-store"
    state = archive.load(user_id)
    for page in state["pages"]:
        if inactive := inactive_definitions(page.get("changes", [])):
            page["inactive"] = inactive
        if restricted := restricted_definitions(page.get("changes", [])):
            page["restricted"] = restricted
    if (pages := state["pages"]) and agent.short_term.has_recent_answer(user_id, pages[-1]["answer"]):
        state["recorded"] = True
    return state


@app.get("/scene/memory-status")
def memory_status(response: Response, user_id: str = Query(min_length=1, max_length=128)):
    """记录与现况分列。历史候选命中不代表它在那一轮新写入。"""
    response.headers["Cache-Control"] = "no-store"
    rows = list(agent.short_term.recent_writes(user_id))
    facts = {text for _, batch, _, _ in rows for text in batch}
    try:
        active = agent.store.active_texts(user_id, facts) if facts else set()
    except ApiException:
        active = None
    return [
        {
            "at": at, "candidates": len(batch), "written": written, "skipped": skipped,
            "active": len(set(batch) & active) if active is not None else None,
        }
        for at, batch, written, skipped in rows
    ]


@app.put("/scene/state")
def save_scene(data: SceneSave, user_id: str = Query(min_length=1, max_length=128)):
    return _commit(user_id, data)


@app.patch("/scene/state")
def patch_scene(data: ScenePatch, user_id: str = Query(min_length=1, max_length=128)):
    return _commit(user_id, data)


def _commit(user_id: str, data: SceneSave | ScenePatch):
    try:
        revision = archive.save(
            user_id, data, sync_route=agent.agenda.sync_route if agent.agenda else None
        )
    except ValueError as exc:
        raise HTTPException(422, "场景存档超出限制或修改无效") from exc
    if revision is None:
        raise HTTPException(status_code=409, detail="场景已在其他页面更新")
    return {"revision": revision}


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.websocket("/scene/ws")
async def live_scene(socket: WebSocket):
    """每轮一条独立连接。工具回执只在发起调用的连接和世界内有效。"""
    origin = socket.headers.get("origin")
    if origin and urlsplit(origin).netloc != socket.headers.get("host"):
        await socket.close(code=1008)
        return
    await socket.accept()
    loop = asyncio.get_running_loop()
    try:
        req = SceneRequest.model_validate(
            await asyncio.wait_for(socket.receive_json(), 10)
        )
        version = req.world.version if req.world else None

        async def exchange(kind: str, payload: dict) -> dict:
            call_id = uuid4().hex
            await socket.send_json(
                {
                    "type": kind,
                    "id": call_id,
                    "version": version,
                    "payload": payload,
                }
            )
            timeout = 24 if kind == "apply" and payload["scene"].get("probes") else 15
            ack = await asyncio.wait_for(socket.receive_json(), timeout)
            if (
                not isinstance(ack, dict)
                or ack.get("id") != call_id
                or ack.get("version") != version
                or type(ack.get("ok")) is not bool
                or len(json.dumps(ack, ensure_ascii=False)) > 14000
            ):
                raise RuntimeError("无效的浏览器回执")
            return ack

        def browser(kind: str, payload: dict) -> dict:
            future = asyncio.run_coroutine_threadsafe(exchange(kind, payload), loop)
            return future.result(timeout=26)

        reply = await asyncio.to_thread(agent.render_scene, req, browser=browser)
        # 页面已经在 apply 阶段交付，只确认结果，避免重复执行。
        done = {"type": "done", "applied": reply.scene is not None, "recorded": reply.recorded}
        if reply.scene is None:
            done["answer"] = reply.answer
        if reply.incomplete:
            done["incomplete"] = True
        if reply.confirmation:
            done["confirmation"] = reply.confirmation
        await socket.send_json(done)
        await socket.close()
    except WebSocketDisconnect:
        return
    except (ValidationError, json.JSONDecodeError):
        await socket.close(code=1008)
    except Exception:
        logging.getLogger(__name__).exception("浏览器交互中断")
        await socket.close(code=1011)
