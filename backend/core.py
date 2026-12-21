"""Vexia Zovex backend core: keyless connector registry + upstream calls.

Shared by the FastAPI app (app.py) and the MCP server (mcp_server.py).
No framework imports here on purpose: plain asyncio + httpx, easy to test.
"""
import asyncio
import base64
import json
import os
import time
from urllib.parse import quote

import httpx

TIMEOUT = float(os.environ.get("ZOVEX_TIMEOUT", "12") or 12)
IMAGE_TIMEOUT = float(os.environ.get("ZOVEX_IMAGE_TIMEOUT", "25") or 25)

# Same registry (and priority order) as the Android app's keyless connectors.
CONNECTORS = [
    {"id": "g4f-auto", "name": "G4F Auto Router", "baseUrl": "https://g4f.space", "defaultModel": "gpt-4o-mini", "isLocal": False, "priority": 1},
    {"id": "g4f-pollinations", "name": "G4F Pollinations Proxy", "baseUrl": "https://g4f.space", "defaultModel": "openai", "isLocal": False, "priority": 2},
    {"id": "g4f-groq", "name": "G4F Groq Proxy", "baseUrl": "https://g4f.space", "defaultModel": "llama-3.3-70b-versatile", "isLocal": False, "priority": 3},
    {"id": "g4f-gemini", "name": "G4F Gemini Proxy", "baseUrl": "https://g4f.space", "defaultModel": "gemini-2.0-flash", "isLocal": False, "priority": 4},
    {"id": "g4f-nvidia", "name": "G4F NVIDIA Proxy", "baseUrl": "https://g4f.space", "defaultModel": "meta/llama-3.1-70b-instruct", "isLocal": False, "priority": 5},
    {"id": "local-ollama", "name": "Local Termux / Ollama", "baseUrl": "http://localhost:11434/v1", "defaultModel": "llama3.2", "isLocal": True, "priority": 6},
    {"id": "local-g4f", "name": "Local G4F Server", "baseUrl": "http://localhost:1337/v1", "defaultModel": "gpt-4o-mini", "isLocal": True, "priority": 7},
]

# Extra free image endpoints tried server-side (same experimental set as the app).
IMAGE_ENDPOINTS = [
    "https://cvron.alwaysdata.net/cvronai/flux-dev.php?prompt=",
    "https://cvron.alwaysdata.net/cvronai/nanobanana2.php?prompt=",
    "https://cvron.alwaysdata.net/cvronai/multi-gen.php?model=dalle-three&prompt=",
]


def connector_list():
    """Registry, with the optional server-side Groq key prepended when set."""
    out = list(CONNECTORS)
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if key:
        out.insert(0, {
            "id": "groq-server-key", "name": "Groq (server key)",
            "baseUrl": "https://api.groq.com/openai/v1",
            "defaultModel": "llama-3.3-70b-versatile",
            "isLocal": False, "priority": 0, "apiKey": key,
        })
    return out


def public_connectors():
    """Connectors safe to expose over HTTP (never includes apiKey values)."""
    return [
        {k: v for k, v in c.items() if k != "apiKey"}
        for c in sorted(connector_list(), key=lambda c: c.get("priority", 99))
    ]


def chat_url(base):
    base = str(base or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def ordered_connectors(model=None):
    conns = sorted(connector_list(), key=lambda c: c.get("priority", 99))
    if model:
        exact = [c for c in conns if c.get("defaultModel") == model]
        if exact:
            conns = exact + [c for c in conns if c not in exact]
    return conns


def _messages(messages):
    out = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        content = m.get("content", "")
        if isinstance(content, list):
            out.append({"role": m.get("role", "user"), "content": content})
        else:
            out.append({"role": m.get("role", "user"), "content": str(content)})
    return out


def _extract_text(data):
    try:
        choices = (data or {}).get("choices") or []
        if not choices:
            return ""
        ch = choices[0] or {}
        for src in (ch.get("message"), ch.get("delta"), ch):
            if isinstance(src, dict):
                txt = src.get("content") or src.get("text") or ""
                if isinstance(txt, str) and txt:
                    return txt
    except Exception:
        return ""
    return ""


def _headers(conn):
    return {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + (conn.get("apiKey") or "keyless"),
    }


async def call_connector(conn, messages, timeout=None, extra=None):
    """One non-streaming chat completion against a single connector."""
    payload = {
        "model": conn["defaultModel"],
        "messages": _messages(messages),
        "stream": False,
        "temperature": 0.7,
    }
    if extra:
        payload.update(extra)
    async with httpx.AsyncClient(timeout=timeout or TIMEOUT) as client:
        r = await client.post(chat_url(conn["baseUrl"]), json=payload, headers=_headers(conn))
        if r.status_code >= 400:
            raise RuntimeError("%s HTTP %s" % (conn["name"], r.status_code))
        ctype = r.headers.get("content-type", "")
        if "application/json" in ctype:
            text = _extract_text(r.json())
            if text.strip():
                return text.strip()
            raise RuntimeError("Empty response from %s" % conn["name"])
        raw = (r.text or "").strip()
        if not raw:
            raise RuntimeError("Empty response from %s" % conn["name"])
        try:
            text = _extract_text(json.loads(raw))
        except Exception:
            text = ""
        return (text or raw).strip()


async def chat(messages, model=None):
    """Try connectors in order until one answers. Returns (text, connector)."""
    errors = []
    for conn in ordered_connectors(model):
        try:
            text = await call_connector(conn, messages)
            return text, conn
        except Exception as e:  # noqa: BLE001 - fallthrough is the point
            errors.append("%s: %s" % (conn["name"], e))
    raise RuntimeError("All connectors failed: " + " | ".join(errors[-3:]))


async def _stream_connector(conn, messages):
    payload = {
        "model": conn["defaultModel"],
        "messages": _messages(messages),
        "stream": True,
        "temperature": 0.7,
    }
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        async with client.stream("POST", chat_url(conn["baseUrl"]), json=payload, headers=_headers(conn)) as r:
            if r.status_code >= 400:
                raise RuntimeError("%s HTTP %s" % (conn["name"], r.status_code))
            async for line in r.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    j = json.loads(data)
                except Exception:
                    continue
                ch = (j.get("choices") or [{}])[0] or {}
                piece = ""
                for src in (ch.get("delta"), ch.get("message"), ch):
                    if isinstance(src, dict):
                        piece = src.get("content") or src.get("text") or ""
                        if piece:
                            break
                if piece:
                    yield piece


async def stream_chat(messages, model=None):
    """Yield (connector, text_chunk) from the first connector that streams."""
    errors = []
    for conn in ordered_connectors(model):
        got = False
        try:
            async for piece in _stream_connector(conn, messages):
                got = True
                yield conn, piece
            if got:
                return
            errors.append("%s: empty stream" % conn["name"])
        except Exception as e:  # noqa: BLE001
            errors.append("%s: %s" % (conn["name"], e))
            if got:
                return
    raise RuntimeError("All connectors failed: " + " | ".join(errors[-3:]))


async def ping_connector(conn):
    t0 = time.time()
    try:
        await call_connector(
            conn, [{"role": "user", "content": "ping"}],
            timeout=8, extra={"max_tokens": 1},
        )
        ms = int((time.time() - t0) * 1000)
        return {"id": conn["id"], "name": conn["name"], "ok": True,
                "text": "Online \u00b7 %dms" % ms, "ms": ms}
    except Exception as e:  # noqa: BLE001
        ms = int((time.time() - t0) * 1000)
        return {"id": conn["id"], "name": conn["name"], "ok": False,
                "text": "Failed \u00b7 %s" % str(e)[:60], "ms": ms}


async def ping_all():
    conns = ordered_connectors()
    return await asyncio.gather(*[ping_connector(c) for c in conns])


def _hunt_url(obj, depth=0):
    if depth > 4 or obj is None:
        return None
    if isinstance(obj, str):
        s = obj.strip()
        if s.startswith(("http://", "https://")):
            path = s.lower().split("?")[0]
            if path.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
                return s
        return None
    if isinstance(obj, list):
        for item in obj:
            found = _hunt_url(item, depth + 1)
            if found:
                return found
    if isinstance(obj, dict):
        for k in ("url", "image", "result", "output", "src", "link"):
            if k in obj:
                found = _hunt_url(obj[k], depth + 1)
                if found:
                    return found
        for v in obj.values():
            found = _hunt_url(v, depth + 1)
            if found:
                return found
    return None


async def make_image_url(prompt):
    """Server-side image attempt (no phone CORS): JSON url or data URL."""
    errors = []
    async with httpx.AsyncClient(timeout=IMAGE_TIMEOUT, follow_redirects=True) as client:
        for ep in IMAGE_ENDPOINTS:
            try:
                r = await client.get(
                    ep + quote(str(prompt)),
                    headers={"Accept": "application/json, image/*"},
                )
                if r.status_code >= 400:
                    errors.append("%s HTTP %s" % (ep.split("/")[-1], r.status_code))
                    continue
                ctype = r.headers.get("content-type", "")
                if ctype.startswith("image/"):
                    if len(r.content) > 3_000_000:
                        errors.append("%s: image too large" % ep.split("/")[-1])
                        continue
                    return {
                        "url": None,
                        "dataUrl": "data:%s;base64,%s" % (
                            ctype, base64.b64encode(r.content).decode("ascii")),
                        "via": ep, "prompt": prompt,
                    }
                try:
                    data = r.json()
                except Exception:
                    data = None
                found = _hunt_url(data)
                if found:
                    return {"url": found, "dataUrl": None, "via": ep, "prompt": prompt}
                errors.append("%s: no image url in response" % ep.split("/")[-1])
            except Exception as e:  # noqa: BLE001
                errors.append("%s: %s" % (ep.split("/")[-1], e))
    raise RuntimeError("Image generation failed: " + " | ".join(errors))
