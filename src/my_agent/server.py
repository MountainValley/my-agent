import asyncio
import json
import logging
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import (
    FastAPI,
    Header,
    HTTPException,
    Query,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError

from my_agent.agent import Agent
from my_agent.scene import SceneRequest, SceneResponse
from my_agent.scene_archive import SceneArchive, SceneSave

app = FastAPI()
agent = Agent()
archive = SceneArchive(agent.short_term.db_path)
STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount(
    "/scene-assets", StaticFiles(directory=STATIC_DIR / "scene"), name="scene-assets"
)


class ChatRequest(BaseModel):
    user_id: str
    message: str


class ChatResponse(BaseModel):
    answer: str
    trace: list[dict]


@app.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest) -> ChatResponse:
    answer, trace = agent.chat_with_trace(req.user_id, req.message)
    return ChatResponse(answer=answer, trace=trace)


@app.get("/scene", response_class=HTMLResponse)
def scene_page() -> HTMLResponse:
    return HTMLResponse(
        (STATIC_DIR / "scene.html").read_text(encoding="utf-8"),
        headers={
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "frame-src 'none'; object-src 'none'; base-uri 'none'",
        },
    )


@app.get("/scene/state")
def load_scene(response: Response, user_id: str = Query(min_length=1, max_length=128)):
    response.headers["Cache-Control"] = "no-store"
    return archive.load(user_id)


@app.put("/scene/state")
def save_scene(data: SceneSave, user_id: str = Query(min_length=1, max_length=128)):
    revision = archive.save(user_id, data)
    if revision is None:
        raise HTTPException(status_code=409, detail="场景已在其他页面更新")
    return {"revision": revision}


@app.post("/scene", response_model=SceneResponse)
def scene(
    req: SceneRequest, accept: str = Header("")
) -> SceneResponse | StreamingResponse:
    if "application/x-ndjson" in accept:
        return StreamingResponse(
            _scene_events(req),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
    return agent.render_scene(req)


async def _scene_events(req: SceneRequest):
    # Agent 和工具都是同步的，队列只在本次请求内传递可展示的内容。
    loop = asyncio.get_running_loop()
    events = asyncio.Queue()

    def preview(answer: str):
        loop.call_soon_threadsafe(events.put_nowait, {"preview": answer})

    async def generate():
        try:
            reply = await asyncio.to_thread(agent.render_scene, req, preview)
            await events.put(reply.model_dump())
        except Exception:
            logging.getLogger(__name__).exception("场景生成失败")
            await events.put({"error": "场景生成失败"})

    task = asyncio.create_task(generate())
    try:
        while True:
            event = await events.get()
            yield json.dumps(event, ensure_ascii=False) + "\n"
            if "preview" not in event:
                break
    finally:
        task.cancel()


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
            ack = await asyncio.wait_for(socket.receive_json(), 15)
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
            return future.result(timeout=17)

        reply = await asyncio.to_thread(agent.render_scene, req, browser=browser)
        # 页面已经在 apply 阶段交付，只确认结果，避免重复执行。
        done = {"type": "done", "answer": reply.answer, "applied": reply.scene is not None}
        if reply.incomplete:
            done["incomplete"] = True
        await socket.send_json(done)
        await socket.close()
    except WebSocketDisconnect:
        return
    except (ValidationError, json.JSONDecodeError):
        await socket.close(code=1008)
    except Exception:
        logging.getLogger(__name__).exception("浏览器交互中断")
        await socket.close(code=1011)
