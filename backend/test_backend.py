"""Backend smoke tests (no network): upstream calls are monkeypatched.

Run:  python test_backend.py        (from repo root or backend/)
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import core  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from app import app  # noqa: E402

okAll = True


def ok(cond, label):
    global okAll
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        okAll = False


# --- fake upstreams -------------------------------------------------------
LAST_MESSAGES = []


async def fake_call_connector(conn, messages, timeout=None, extra=None):
    LAST_MESSAGES.clear()
    LAST_MESSAGES.extend(messages or [])
    if conn["id"] == "g4f-auto":
        raise RuntimeError("G4F Auto Router HTTP 429")
    if conn["id"] == "g4f-pollinations":
        return "Hello from the backend."
    raise RuntimeError("nope")


async def fake_stream_connector(conn, messages):
    if conn["id"] == "g4f-auto":
        raise RuntimeError("G4F Auto Router HTTP 503")
    yield "Streamed "
    yield "reply."


async def fake_ping_connector(conn):
    online = not str(conn.get("baseUrl", "")).startswith("http://localhost")
    return {"id": conn["id"], "name": conn["name"], "ok": online,
            "text": "Online \u00b7 12ms" if online else "Failed \u00b7 refused",
            "ms": 12}


async def fake_make_image_url(prompt):
    return {"url": "https://example.com/img.png", "dataUrl": None,
            "via": "fake", "prompt": prompt}


core.call_connector = fake_call_connector
core._stream_connector = fake_stream_connector
core.ping_connector = fake_ping_connector
core.make_image_url = fake_make_image_url

client = TestClient(app)

# --- health / registry ----------------------------------------------------
r = client.get("/api/health")
ok(r.status_code == 200 and r.json()["status"] == "ok", "GET /api/health")
ok(r.json()["connectors"] >= 7, "health counts registry")

r = client.get("/api/connectors")
ids = [c["id"] for c in r.json()["connectors"]]
ok("g4f-auto" in ids and "local-ollama" in ids, "GET /api/connectors lists registry")
ok(all("apiKey" not in c for c in r.json()["connectors"]), "registry never exposes apiKey")

r = client.get("/api/connectors/ping")
ok(r.status_code == 200 and r.json()["online"] == 5, "ping: 5 cloud online, 2 local down")

r = client.get("/api/diagnostics")
ok(r.status_code == 200 and r.json()["reachable"] is True, "diagnostics reachable=true")
ok("apiKey" not in r.text and isinstance(r.json()["server_groq_key"], bool), "diagnostics leak no key material")

# --- /api/chat with fallthrough -------------------------------------------
r = client.post("/api/chat", json={"prompt": "hello"})
j = r.json()
ok(r.status_code == 200 and j["text"] == "Hello from the backend.", "/api/chat answers")
ok(j["connector"] == "g4f-pollinations", "/api/chat falls through 429 to next connector")

r = client.post("/api/chat", json={})
ok(r.status_code == 400, "/api/chat rejects empty input")

# --- OpenAI-compatible ------------------------------------------------------
r = client.post("/v1/chat/completions", json={
    "model": "openai",
    "messages": [{"role": "user", "content": "hi"}],
    "stream": False,
})
j = r.json()
ok(r.status_code == 200, "/v1/chat/completions 200")
ok(j["choices"][0]["message"]["content"] == "Hello from the backend.", "openai shape: content")
ok(j["model"] == "openai", "openai shape: requested model connector first")

r = client.post("/v1/chat/completions", json={
    "model": "openai",
    "messages": [{"role": "user", "content": "hi"}],
    "stream": True,
})
body = r.text
ok("text/event-stream" in r.headers.get("content-type", ""), "stream content-type is event-stream")
ok("data: [DONE]" in body, "stream ends with [DONE]")
ok("Streamed " in body and "reply." in body, "stream carries chunks")
ok('"finish_reason": "stop"' in body.replace(" ", "") or '"finish_reason":"stop"' in body.replace(" ", ""), "stream finish chunk")

r = client.get("/v1/models")
ok(r.status_code == 200 and any(m["id"] == "gpt-4o-mini" for m in r.json()["data"]), "GET /v1/models")

# --- image + dashboard ------------------------------------------------------
r = client.get("/api/image", params={"prompt": "a goat"})
ok(r.status_code == 200 and r.json()["url"] == "https://example.com/img.png", "GET /api/image")

r = client.get("/")
ok(r.status_code == 200 and "Vexia Zovex Backend" in r.text, "dashboard served at /")

# --- MCP server tools -------------------------------------------------------
import mcp_server  # noqa: E402


async def mcp_checks():
    tools = await mcp_server.mcp.list_tools()
    names = {t.name for t in tools}
    ok({"vexia_health", "vexia_list_connectors", "vexia_ping_connectors",
        "vexia_diagnose", "vexia_chat", "vexia_make_image",
        "vexia_list_tools", "vexia_run_skill"} <= names,
       "MCP tools registered: %s" % sorted(names))
    out = await mcp_server.vexia_chat("hello")
    ok("Hello from the backend." in out and "g4f-pollinations" in out, "MCP vexia_chat falls through")
    out = await mcp_server.vexia_health()
    ok('"status": "ok"' in out, "MCP vexia_health")


asyncio.run(mcp_checks())

# --- tools registry + skill runs -------------------------------------------
r = client.get("/api/tools")
j = r.json()
ok(r.status_code == 200, "GET /api/tools")
ok(any(t["id"] == "ping" for t in j["backendTools"]), "tools list includes backend ping")
ok(any(s_["id"] == "code-review" for s_ in j["skills"]), "tools list includes code-review skill")
ok(len(j["skills"]) >= 14, "at least 14 skills incl. study modes")
ok(any(s_["id"] == "quiz-me" and s_["category"] == "Study" for s_ in j["skills"]), "study skills listed")

r = client.post("/api/tools/code-review/run", json={"prompt": "def f(): pass"})
j = r.json()
ok(r.status_code == 200 and j["text"] == "Hello from the backend.", "skill run answers")
ok(j["skill"]["id"] == "code-review", "skill run echoes skill id")
ok(LAST_MESSAGES and "CODE-REVIEW mode" in str(LAST_MESSAGES[0].get("content", "")),
   "skill system prompt reaches the engine")
ok(LAST_MESSAGES and LAST_MESSAGES[-1].get("content") == "def f(): pass", "skill user input forwarded")

r = client.post("/api/tools/nope/run", json={"prompt": "x"})
ok(r.status_code == 404, "unknown skill is 404")

r = client.post("/api/tools/build-fix/run", json={"prompt": "  "})
ok(r.status_code == 400, "empty skill input is 400")


async def mcp_tool_checks():
    out = await mcp_server.vexia_list_tools()
    ok("code-review" in out and "backendTools" in out, "MCP vexia_list_tools")
    out = await mcp_server.vexia_run_skill("build-fix", "TypeError: boom")
    ok("Hello from the backend." in out and '"build-fix"' in out, "MCP vexia_run_skill")
    out = await mcp_server.vexia_run_skill("nope", "x")
    ok("error" in out, "MCP vexia_run_skill unknown skill errors cleanly")


asyncio.run(mcp_tool_checks())

print("BACKEND TESTS PASSED" if okAll else "BACKEND TESTS FAILED")
sys.exit(0 if okAll else 1)
