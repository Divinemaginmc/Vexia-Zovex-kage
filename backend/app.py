"""Vexia Zovex backend (FastAPI).

Run:  uvicorn app:app --host 0.0.0.0 --port 8000      (from inside backend/)
Or:   python app.py

Endpoints:
  GET  /                        dashboard (static/dashboard.html)
  GET  /api/health              liveness + registry size
  GET  /api/connectors          public connector registry (no keys)
  GET  /api/connectors/ping     parallel ping of every connector
  GET  /api/diagnostics         health + ping + server facts (no secrets)
  POST /api/chat                {prompt} or {messages} -> {text, connector}
  GET  /api/image?prompt=...    server-side image attempt (JSON url or data URL)
  POST /v1/chat/completions     OpenAI-compatible (stream or not) - point the
                                Android app's custom connector at
                                http://<this-host>:8000/v1

Auth: none by design (it is meant for your own LAN / Termux). Do not expose
it publicly without putting your own auth/reverse-proxy in front.
"""
import json
import os
import platform
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse  # noqa: E402
from pydantic import BaseModel  # noqa: E402

import core  # noqa: E402

VERSION = "1.0.0"
HERE = os.path.dirname(os.path.abspath(__file__))

app = FastAPI(title="Vexia Zovex Backend", version=VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class ChatIn(BaseModel):
    prompt: str | None = None
    system: str | None = None
    messages: list | None = None
    model: str | None = None


def _openai_error(message, status=502, etype="upstream_error"):
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": etype, "param": None, "code": None}},
    )


def _build_messages(body: ChatIn):
    if body.messages:
        return body.messages
    msgs = []
    if body.system:
        msgs.append({"role": "system", "content": body.system})
    if body.prompt:
        msgs.append({"role": "user", "content": body.prompt})
    return msgs


@app.get("/api/health")
async def health():
    return {
        "status": "ok",
        "app": "Vexia Zovex Backend",
        "version": VERSION,
        "connectors": len(core.public_connectors()),
        "time": int(time.time()),
    }


@app.get("/api/connectors")
async def connectors():
    return {"connectors": core.public_connectors()}


@app.get("/api/connectors/ping")
async def connectors_ping():
    results = await core.ping_all()
    return {"results": results, "online": sum(1 for r in results if r["ok"])}


@app.get("/api/diagnostics")
async def diagnostics():
    results = await core.ping_all()
    online = sum(1 for r in results if r["ok"])
    return {
        "status": "ok",
        "app": "Vexia Zovex Backend",
        "version": VERSION,
        "python": platform.python_version(),
        "platform": platform.platform()[:160],
        "server_groq_key": bool(os.environ.get("GROQ_API_KEY")),
        "connectors": results,
        "online": online,
        "reachable": online > 0,
    }


@app.post("/api/chat")
async def api_chat(body: ChatIn):
    messages = _build_messages(body)
    if not messages:
        return _openai_error("prompt or messages is required", status=400, etype="invalid_request_error")
    try:
        text, conn = await core.chat(messages, model=body.model)
    except RuntimeError as e:
        return _openai_error(str(e))
    return {
        "text": text,
        "connector": conn["id"],
        "connectorName": conn["name"],
        "model": conn["defaultModel"],
    }


@app.get("/api/tools")
async def api_tools():
    return {"backendTools": core.BACKEND_TOOLS, "skills": core.public_skills()}


@app.post("/api/tools/{skill_id}/run")
async def api_run_skill(skill_id: str, body: ChatIn):
    skill = core.get_skill(skill_id)
    if not skill:
        return _openai_error("unknown skill: " + skill_id, status=404, etype="invalid_request_error")
    user_input = body.prompt or ""
    if body.messages:
        user_input = "\n".join(
            str(m.get("content", "")) for m in body.messages if isinstance(m, dict))
    if not user_input.strip():
        return _openai_error("input is required", status=400, etype="invalid_request_error")
    try:
        text, conn, _skill = await core.run_skill(skill_id, user_input)
    except RuntimeError as e:
        return _openai_error(str(e))
    return {
        "text": text,
        "connector": conn["id"],
        "connectorName": conn["name"],
        "model": conn["defaultModel"],
        "skill": {"id": skill["id"], "name": skill["name"]},
    }


@app.get("/api/image")
async def api_image(prompt: str = ""):
    if not prompt.strip():
        return _openai_error("prompt query parameter is required", status=400, etype="invalid_request_error")
    try:
        result = await core.make_image_url(prompt)
    except RuntimeError as e:
        return _openai_error(str(e))
    return result


async def _openai_stream(messages, model):
    cid = "chatcmpl-" + uuid.uuid4().hex[:16]
    created = int(time.time())
    current_model = model or "vexia-auto"

    def chunk(delta, finish=None):
        payload = {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": current_model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        return "data: %s\n\n" % json.dumps(payload)

    yield chunk({"role": "assistant"})
    try:
        async for conn, piece in core.stream_chat(messages, model):
            current_model = conn.get("defaultModel") or current_model
            yield chunk({"content": piece})
    except RuntimeError as e:
        yield "data: %s\n\n" % json.dumps(
            {"error": {"message": str(e), "type": "upstream_error"}})
        yield "data: [DONE]\n\n"
        return
    yield chunk({}, finish="stop")
    yield "data: [DONE]\n\n"


@app.post("/v1/chat/completions")
async def openai_chat(request: Request):
    try:
        body = await request.json()
    except Exception:
        return _openai_error("Invalid JSON body", status=400, etype="invalid_request_error")
    messages = body.get("messages") or []
    model = body.get("model")
    stream = bool(body.get("stream"))
    if not messages:
        return _openai_error("messages is required", status=400, etype="invalid_request_error")
    if stream:
        return StreamingResponse(
            _openai_stream(messages, model),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    try:
        text, conn = await core.chat(messages, model=model)
    except RuntimeError as e:
        return _openai_error(str(e))
    return {
        "id": "chatcmpl-" + uuid.uuid4().hex[:16],
        "object": "chat.completion",
        "created": int(time.time()),
        "model": conn["defaultModel"],
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


@app.get("/v1/models")
async def openai_models():
    data = [
        {"id": c["defaultModel"], "object": "model", "owned_by": "vexia-zovex-backend"}
        for c in core.public_connectors()
    ]
    return {"object": "list", "data": data}


@app.get("/")
@app.get("/dashboard")
async def dashboard():
    page = os.path.join(HERE, "static", "dashboard.html")
    if os.path.exists(page):
        return FileResponse(page, media_type="text/html")
    return JSONResponse({"app": "Vexia Zovex Backend", "version": VERSION,
                         "dashboard": "static/dashboard.html missing"})


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.environ.get("ZOVEX_HOST", "0.0.0.0"),
        port=int(os.environ.get("ZOVEX_PORT", "8000")),
    )
