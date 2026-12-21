"""Vexia Zovex MCP server (Model Context Protocol).

Exposes the backend's keyless connectors as MCP tools any MCP client
(Claude Desktop, Cursor, custom agents...) can call:

  vexia_health()            liveness + registry size
  vexia_list_connectors()   the connector registry (no keys)
  vexia_ping_connectors()   parallel ping of every connector
  vexia_diagnose()          health + ping summary
  vexia_chat(prompt, system="")   chat via the keyless chain -> text
  vexia_make_image(prompt)  server-side image attempt -> url / dataUrl JSON

Run:            python mcp_server.py
Env:            ZOVEX_MCP_HOST (0.0.0.0), ZOVEX_MCP_PORT (8001),
                ZOVEX_MCP_TRANSPORT (streamable-http | sse | stdio)

Streamable HTTP endpoint: http://<host>:8001/mcp
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcp.server.fastmcp import FastMCP  # noqa: E402

import core  # noqa: E402

HOST = os.environ.get("ZOVEX_MCP_HOST", "0.0.0.0")
PORT = int(os.environ.get("ZOVEX_MCP_PORT", "8001") or 8001)

mcp = FastMCP(
    "Vexia-Zovex",
    instructions=(
        "Zovex backend tools: keyless OpenAI-compatible connectors (chat), "
        "connector health/ping, diagnostics and server-side image generation. "
        "No API keys are needed or exposed."
    ),
    host=HOST,
    port=PORT,
)


def _dump(obj, limit=8000):
    return json.dumps(obj, indent=1)[:limit]


@mcp.tool()
async def vexia_health() -> str:
    """Liveness check for the Zovex backend."""
    return _dump({
        "status": "ok",
        "app": "Vexia Zovex MCP",
        "connectors": len(core.public_connectors()),
        "time": int(time.time()),
    })


@mcp.tool()
async def vexia_list_connectors() -> str:
    """List the keyless connector registry (id, name, baseUrl, model)."""
    return _dump({"connectors": core.public_connectors()})


@mcp.tool()
async def vexia_ping_connectors() -> str:
    """Ping every connector in parallel and report online/offline + latency."""
    results = await core.ping_all()
    return _dump({
        "online": sum(1 for r in results if r["ok"]),
        "results": results,
    })


@mcp.tool()
async def vexia_diagnose() -> str:
    """Health + connector ping summary for troubleshooting."""
    results = await core.ping_all()
    online = sum(1 for r in results if r["ok"])
    return _dump({
        "status": "ok" if online else "degraded",
        "online": online,
        "total": len(results),
        "server_groq_key": bool(os.environ.get("GROQ_API_KEY")),
        "results": results,
    })


@mcp.tool()
async def vexia_chat(prompt: str, system: str = "") -> str:
    """Chat through the keyless connector chain. Returns the reply text."""
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    try:
        text, conn = await core.chat(messages)
        return _dump({
            "text": text,
            "connector": conn["id"],
            "connectorName": conn["name"],
            "model": conn["defaultModel"],
        }, limit=12000)
    except RuntimeError as e:
        return _dump({"error": str(e)})


@mcp.tool()
async def vexia_make_image(prompt: str) -> str:
    """Try the free server-side image endpoints. Returns JSON with url or dataUrl."""
    try:
        result = await core.make_image_url(prompt)
        if result.get("dataUrl"):
            result = {**result, "dataUrl": result["dataUrl"][:64] + "\u2026[truncated]"}
        return _dump(result)
    except RuntimeError as e:
        return _dump({"error": str(e)})


@mcp.tool()
async def vexia_list_tools() -> str:
    """List backend tools and ECC-inspired skills available to Zovex."""
    return _dump({
        "backendTools": core.BACKEND_TOOLS,
        "skills": core.public_skills(),
    })


@mcp.tool()
async def vexia_run_skill(skill_id: str, input: str) -> str:
    """Run an ECC-inspired skill (code-review, security-audit, build-fix, ...)
    on the given input through the keyless connector chain."""
    try:
        text, conn, skill = await core.run_skill(skill_id, input)
        return _dump({
            "text": text,
            "connector": conn["id"],
            "connectorName": conn["name"],
            "model": conn["defaultModel"],
            "skill": {"id": skill["id"], "name": skill["name"]},
        }, limit=12000)
    except KeyError as e:
        return _dump({"error": str(e)})
    except RuntimeError as e:
        return _dump({"error": str(e)})


if __name__ == "__main__":
    transport = os.environ.get("ZOVEX_MCP_TRANSPORT", "streamable-http")
    mcp.run(transport=transport)
