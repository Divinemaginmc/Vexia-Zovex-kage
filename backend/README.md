# Vexia Zovex Backend (FastAPI + MCP)

A Python backend that sits next to the Android app. The APK stays a single
self-contained HTML file; this backend is the optional "advanced" layer:
it proxies the keyless connectors server-side (so the phone never hits CORS
or mixed-content errors), serves an OpenAI-compatible API the app can use as
a connector, tries free image endpoints server-side, and exposes everything
again as **MCP tools** for agents (Claude Desktop, Cursor, …).

```
Android app (Capacitor WebView) ──http://<host>:8000/v1──▶ FastAPI ──▶ g4f.space / Pollinations / Ollama…
        ▲                                                    │
        └──────── custom connector in the app ───────────────┘
MCP clients ──http://<host>:8001/mcp──▶ MCP server ──▶ same core engine
Browser dashboard ──http://<host>:8000/──▶ status, ping, chat + image testers
```

## Quick start

```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python app.py          # FastAPI on http://0.0.0.0:8000
python mcp_server.py   # MCP  on http://0.0.0.0:8001/mcp
```

Tests (no network needed, upstreams are faked):

```bash
python test_backend.py
```

## Run it on your phone with Termux (Android-friendly)

The APK itself can't run FastAPI, but Termux on the same phone can — then the
app talks to `http://localhost:8000/v1` like any local connector:

```bash
pkg install python
cd backend && python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Or run it on a PC/Raspberry Pi on the same Wi-Fi and use that machine's LAN IP
(e.g. `http://192.168.1.50:8000/v1`) from the phone.

## Connect the Android app

The app also has a **Tools tab** (drawer → Tools): save this backend's URL
there to ping/diagnose the server from the phone, and run the ECC-inspired
skills from the same sheet. Skills also run through the app's normal chat
chain when no backend is configured.

1. Start the backend (`python app.py`).
2. In Zovex: **Settings → Keyless connectors → Connectors…**
3. Under **Add your own connector**: URL `http://<host>:8000/v1`, model
   `gpt-4o-mini` (or any model from `/v1/models`), no key needed.
4. Tap it to select it first. Test ping should go green.

Streaming works end-to-end (the app asks for `stream: true`; the backend
proxies SSE). If the backend is down, the app's normal fallthrough takes over.

## Endpoints

| Route | What it does |
|---|---|
| `GET /` | Dashboard (health, connector ping, chat + image testers) |
| `GET /api/health` | Liveness + registry size |
| `GET /api/connectors` | Public registry (never includes keys) |
| `GET /api/connectors/ping` | Parallel ping of all connectors |
| `GET /api/diagnostics` | Health + ping + server facts (no secrets) |
| `POST /api/chat` | `{prompt}` or `{messages}` → `{text, connector}` |
| `GET /api/image?prompt=…` | Server-side image attempt → `{url}` or `{dataUrl}` |
| `GET /api/tools` | Backend tools + ECC-inspired skills registry |
| `POST /api/tools/{skill_id}/run` | Run a skill on `{input}` → `{text, skill, connector}` |
| `POST /v1/chat/completions` | OpenAI-compatible, stream + non-stream |
| `GET /v1/models` | Model list (the registry's default models) |

## MCP server

Tools: `vexia_health`, `vexia_list_connectors`, `vexia_ping_connectors`,
`vexia_diagnose`, `vexia_chat(prompt, system="")`, `vexia_make_image(prompt)`,
`vexia_list_tools`, `vexia_run_skill(skill_id, input)` (ECC-inspired skills:
code-review, security-audit, architecture-review, build-fix, tdd-coach,
commit-writer, docs-writer, research-brief, plan-decompose, harness-audit).

Claude Desktop / generic MCP client config (streamable HTTP):

```json
{
  "mcpServers": {
    "vexia-zovex": {
      "url": "http://<host>:8001/mcp"
    }
  }
}
```

Stdio alternative (local clients): run `python mcp_server.py` with
`ZOVEX_MCP_TRANSPORT=stdio` and point the client at the command.

## Configuration (environment)

| Variable | Default | Purpose |
|---|---|---|
| `ZOVEX_HOST` / `ZOVEX_PORT` | `0.0.0.0` / `8000` | FastAPI bind |
| `ZOVEX_MCP_HOST` / `ZOVEX_MCP_PORT` | `0.0.0.0` / `8001` | MCP bind |
| `ZOVEX_MCP_TRANSPORT` | `streamable-http` | `streamable-http`, `sse`, or `stdio` |
| `ZOVEX_TIMEOUT` | `12` | Per-connector chat timeout (seconds) |
| `ZOVEX_IMAGE_TIMEOUT` | `25` | Per-endpoint image timeout (seconds) |
| `GROQ_API_KEY` | *(unset)* | Optional: try real Groq first (key stays server-side, never in API responses) |

## Notes & honest limits

- **No auth by design** — it's made for your own LAN/Termux. Don't expose it
  to the public internet without a reverse proxy with auth in front.
- The keyless upstreams are free community endpoints: they rate-limit, go
  down, and vary in quality. The backend (like the app) just walks the chain
  until one answers.
- Prompts sent through cloud connectors go to those third-party servers.
  Local Ollama/G4F entries never leave your network.
- `mcp` is pinned to the 1.x line (`mcp>=1.25,<2`): the 2.x SDK renamed
  FastMCP to MCPServer. Bump deliberately and re-test.

## Files

- `app.py` — FastAPI service + OpenAI-compatible endpoint
- `core.py` — connector registry + upstream chat/stream/ping/image engine
- `mcp_server.py` — MCP tools over the same core
- `static/dashboard.html` — browser dashboard/testers
- `test_backend.py` — offline test suite (fake upstreams)
