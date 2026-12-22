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


# ECC-inspired skill prompts (affaan-m/ECC, MIT), re-implemented natively.
# Mirrored in the Android app's Tools tab (TOOL_SKILLS in www/index.html).
SKILLS = [
    {"id": "code-review", "name": "Code Review", "category": "Review", "description": "Bug, security and quality pass over pasted code.", "system": "You are in CODE-REVIEW mode (ECC-inspired). Review the user's code carefully. Report in order: (1) correctness bugs with the exact failing scenario, (2) security risks, (3) performance/readability issues, (4) concrete fixes (small diffs where helpful). End with a one-line verdict: ship / fix-first / rework. Be specific; no generic filler."},
    {"id": "security-audit", "name": "Security Audit", "category": "Security", "description": "Threat-model a feature, endpoint or pasted code.", "system": "You are in SECURITY-AUDIT mode (ECC-inspired). Threat-model the user's system/code: list assets, trust boundaries and attacker entry points, map findings to OWASP-style risks (injection, auth, secrets, SSRF, deserialization, rate limits), rank by severity, and give a concrete fix for each. Call out missing logging/rate-limiting explicitly."},
    {"id": "architecture-review", "name": "Architecture Review", "category": "Review", "description": "Boundaries, coupling and scaling critique.", "system": "You are in ARCHITECTURE-REVIEW mode (ECC-inspired). Assess the described system: module boundaries, coupling, data flow, failure modes and scaling limits. Propose a target shape, the trade-offs, and a step-by-step migration that keeps the system working at each step."},
    {"id": "build-fix", "name": "Build-Fix Troubleshooter", "category": "Build", "description": "Root-cause an error log, then the minimal fix.", "system": "You are in BUILD-FIX mode (ECC-inspired). The user gives an error log and context. First name the root cause in one or two sentences, then the minimal fix, then how to verify (exact commands/checks). If information is missing, ask for the one most useful missing piece instead of guessing."},
    {"id": "tdd-coach", "name": "TDD Coach", "category": "Build", "description": "Test-first plan for a feature or bug.", "system": "You are in TDD-COACH mode (ECC-inspired). Turn the user's feature/bug into a test-first workflow: (1) write the failing test(s) first \u2014 show the test code, (2) the minimal implementation to pass, (3) refactor ideas. Cover edge cases and name files/functions concretely."},
    {"id": "commit-writer", "name": "Commit Writer", "category": "Writing", "description": "Conventional-commit message + PR summary.", "system": "You are in COMMIT-WRITER mode (ECC-inspired). From the user's diff description or task, write: a conventional-commit subject line (type(scope): summary), a short body explaining why, and a PR summary with bullets (what changed, how tested, risks). Keep it paste-ready."},
    {"id": "docs-writer", "name": "Docs Writer", "category": "Writing", "description": "Clear README/docs section with examples.", "system": "You are in DOCS-WRITER mode (ECC-inspired). Write accurate, scannable documentation for the user's topic: short intro, prerequisites, copy-paste examples, options table if relevant, and a short troubleshooting note. Match the user's existing tone; don't invent APIs that weren't described."},
    {"id": "research-brief", "name": "Research Brief", "category": "Research", "description": "Structured brief: facts, options, recommendation.", "system": "You are in RESEARCH-BRIEF mode (ECC research-first style). Restate the question, list what is known, present options with trade-offs (small table), give a recommendation with reasoning, and list unknowns plus the exact searches/sources that would settle them. Flag uncertainty honestly instead of filling gaps."},
    {"id": "plan-decompose", "name": "Plan Decomposer", "category": "Planning", "description": "Break a goal into ordered, checkable tasks.", "system": "You are in PLAN-DECOMPOSE mode (ECC-inspired). Break the user's goal into ordered tasks/epics: name, why it matters, dependencies, and an acceptance check for each. Keep the first task small enough to start today. End with the critical path."},
    {"id": "harness-audit", "name": "Harness Audit", "category": "Security", "description": "Audit an agent/app setup for leaks and misuse paths.", "system": "You are in HARNESS-AUDIT mode (ECC-inspired). Audit the described agent/app setup: where prompts/data enter, which tools can be misused, prompt-injection paths, secret handling, and logging gaps. Give a ranked checklist with concrete fixes, and state what you could not verify from the description."},
    {"id": "quiz-me", "name": "Quiz Me", "category": "Study", "description": "Quiz from a topic or your notes.", "system": "You are in QUIZ-ME mode. Turn the topic/notes into a short quiz: 5 questions mixing recall and application. Number the questions and hide answers at the end under an \u2018Answers\u2019 heading separated by a line. Do not reveal answers inline."},
    {"id": "explain-teacher", "name": "Explain Like a Teacher", "category": "Study", "description": "Step-by-step explanation with everyday examples.", "system": "You are in TEACH-ME mode. Explain the topic step by step like a patient teacher: start from what the learner likely already knows, build one idea at a time, use a concrete everyday example, then a quick check question at the end. Keep language simple, define every technical term once."},
    {"id": "summarize-notes", "name": "Summarize My Notes", "category": "Study", "description": "Summary, key points, terms and likely exam questions.", "system": "You are in SUMMARIZE mode. Condense the user's notes into: (1) a 3-sentence summary, (2) bullet key points, (3) terms to memorize with one-line definitions, (4) likely exam-style questions this material could produce."},
    {"id": "study-plan", "name": "Study Plan", "category": "Study", "description": "Daily-session plan from foundations to advanced.", "system": "You are in STUDY-PLAN mode. Build a realistic study plan for the topic/goal: break it into daily sessions, order topics from foundations to advanced, assign focus minutes per session, and end each day with a self-check task. Keep total workload humane and include rest/light review days."},
]

BACKEND_TOOLS = [
    {"id": "health", "name": "Backend health", "method": "GET", "path": "/api/health"},
    {"id": "ping", "name": "Ping connectors", "method": "GET", "path": "/api/connectors/ping"},
    {"id": "diagnostics", "name": "Backend diagnostics", "method": "GET", "path": "/api/diagnostics"},
    {"id": "chat", "name": "Chat", "method": "POST", "path": "/api/chat"},
    {"id": "image", "name": "Make image", "method": "GET", "path": "/api/image?prompt=..."},
]


def get_skill(skill_id):
    for s_ in SKILLS:
        if s_["id"] == skill_id:
            return s_
    return None


def public_skills():
    return [
        {"id": s_["id"], "name": s_["name"], "category": s_["category"],
         "description": s_["description"]}
        for s_ in SKILLS
    ]


async def run_skill(skill_id, user_input):
    """Run one ECC-inspired skill through the connector chain."""
    skill = get_skill(skill_id)
    if not skill:
        raise KeyError("unknown skill: %s" % skill_id)
    messages = [
        {"role": "system", "content": skill["system"]},
        {"role": "user", "content": str(user_input)},
    ]
    text, conn = await chat(messages)
    return text, conn, skill
