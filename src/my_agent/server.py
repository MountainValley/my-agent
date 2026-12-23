from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from my_agent.agent import Agent

app = FastAPI()
agent = Agent()
STATIC_DIR = Path(__file__).resolve().parent / "static"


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


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))