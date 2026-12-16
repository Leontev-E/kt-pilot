"""Meta Ads agent (autolaunch and auto-rules) embedded into this app. Enabled only where FB_AGENT_URL is set.

The agent runs in its own container on the same bot token, without polling. This app owns the webhook and the
access list: it forwards the agent's Telegram updates (proposal buttons, its commands) and serves the agent's
Mini App under /fb/, passing each user's role along. The agent is reachable only on the internal Docker network.
"""
from __future__ import annotations

import re
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import access, config

router = APIRouter()
transport: httpx.AsyncBaseTransport | None = None
_client: httpx.AsyncClient | None = None

# agent commands that go to the agent; /start, /help, /ask, /problems stay here; /invite, /users, /team are
# not forwarded: access and roles are managed in KT Pilot
COMMANDS = {"/meta", "/accounts", "/manage", "/status", "/campaign", "/adset", "/check", "/proposals", "/dup",
            "/launch", "/hold", "/resume", "/journal", "/presets", "/preset", "/doctor", "/review", "/midnight",
            "/deletion", "/duplication", "/costs"}
PASS_HEADERS = ("content-type", "content-disposition", "cache-control", "etag", "last-modified", "accept-ranges",
                "content-range")
PUBLIC = re.compile(r"^(media/[\w.\-/]+|api/creatives/\d+/preview)$")   # <img>/<video> sources, no headers


class AgentError(Exception):
    pass


def enabled() -> bool:
    return bool(config.settings.fb_agent_url and config.settings.fb_agent_secret)


def active() -> bool:
    """Whether the old Meta Ads agent is shown in the bot and the Mini App. Not once Facebook runs through the
    FBTool bridge: the agent has no Meta tokens left, and two Facebook sections side by side only confused people."""
    from . import bridge
    return enabled() and not bridge.enabled()


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(base_url=config.settings.fb_agent_url.rstrip("/") + "/",
                                    timeout=httpx.Timeout(180.0, connect=5.0), transport=transport)
    return _client


async def reset_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
    _client = None


def _host_user(user: dict, scope: access.Scope) -> dict:
    return {"id": int(user["tg_id"]), "role": scope.role if scope.active else None,
            "name": access.display_name(user), "username": user.get("username") or None}


# ---------------------------------------------------------------- Telegram updates

def group_command(msg: dict, cmd: str) -> bool:
    """An agent command sent in a group: the agent works in private chats only."""
    return (msg.get("chat") or {}).get("type") != "private" and cmd in COMMANDS


def wants(msg: dict, cmd: str) -> bool:
    """A private message for the agent: its command or a text reply to one of its proposals."""
    if (msg.get("chat") or {}).get("type") != "private":
        return False
    if cmd:
        return cmd in COMMANDS
    reply = msg.get("reply_to_message") or {}
    return bool(msg.get("text")) and (reply.get("text") or "").startswith("Предложение #")


async def forward(update: dict, user: dict, scope: access.Scope) -> None:
    try:
        r = await client().post("internal/tg-update", json={"update": update, "user": _host_user(user, scope)},
                                headers={"X-Internal-Secret": config.settings.fb_agent_secret})
    except httpx.HTTPError as e:
        raise AgentError(type(e).__name__) from None
    if r.status_code != 200:
        raise AgentError(f"HTTP {r.status_code}")


# ---------------------------------------------------------------- Mini App proxy

HEAD = """<meta name="color-scheme" content="light">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Onest:wght@400;500;600;700&display=swap">
<style>
  :root { --bg: #F3F5F8; --card: #FFFFFF; --text: #121826; --hint: #5A6475; --accent: #2255D4; --accent-text: #FFFFFF;
    --ok: #12805C; --warn: #9A6208; --crit: #BF3A2D; --info: #2255D4; color-scheme: light; }
  body { font-family: "Onest", system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  .host-back { display: inline-flex; align-items: center; gap: 4px; margin-bottom: 6px; font-size: 13px; font-weight: 600;
    color: #1A43A8; text-decoration: none; }
</style>
"""
FOOT = """<script>
(function () {
  var tg = window.Telegram && window.Telegram.WebApp;
  if (!tg) return;
  try { tg.setHeaderColor('#F3F5F8'); tg.setBackgroundColor('#F3F5F8'); } catch (e) { /* old clients */ }
  if (tg.BackButton) { tg.BackButton.show(); tg.BackButton.onClick(function () { location.href = '/#home'; }); }
})();
</script>
"""


def _inject(html: str) -> str:
    html = html.replace("<head>", "<head>\n<script>window.API_BASE = '/fb';</script>", 1)
    html = re.sub(r"<title>.*?</title>", "<title>Facebook · KT Pilot</title>", html, count=1, flags=re.S)
    html = html.replace("</head>", HEAD + "</head>", 1)
    html = html.replace('<h1 id="title">Meta Ads Agent</h1>',
                        '<a class="host-back" href="/#home">‹ KT Pilot</a>\n  <h1 id="title">Facebook</h1>', 1)
    return html.replace("</body>", FOOT + "</body>", 1)


def _err(status: int, text: str) -> JSONResponse:
    return JSONResponse({"detail": text}, status_code=status)      # the agent's UI reads `detail`


def _off() -> None:
    if not enabled():
        raise HTTPException(404, "Not found")


@router.get("/fb")
async def fb_root():
    _off()
    return RedirectResponse("/fb/", status_code=307)


@router.get("/fb/")
async def fb_index():
    _off()
    try:
        r = await client().get("")
    except httpx.HTTPError:
        return HTMLResponse(_down_page(), status_code=503)
    if r.status_code != 200:
        return HTMLResponse(_down_page(), status_code=503)
    return HTMLResponse(_inject(r.text), headers={"Cache-Control": "no-cache"})


@router.api_route("/fb/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def fb_proxy(path: str, request: Request):
    _off()
    if not (path.startswith("api/") or path.startswith("media/")):
        raise HTTPException(404, "Not found")
    headers = {}
    dev = request.headers.get("x-dev-token") if config.settings.dev_mode else None
    if dev:                                           # local preview only (tests/dev_server.py)
        headers = {"X-Dev-Token": dev}
    elif not PUBLIC.match(path):
        init = request.headers.get("x-telegram-init-data", "")
        tg = access.validate_init_data(init, config.settings.bot_token)
        if tg is None:
            return _err(401, "Откройте приложение из Telegram")
        user = access.touch_user(tg)
        scope = access.scope_for(user["tg_id"])
        if not scope.active:
            return _err(403, "Доступа пока нет")
        hu = _host_user(user, scope)
        headers = {"X-Telegram-Init-Data": init, "X-Internal-Secret": config.settings.fb_agent_secret,
                   "X-Host-Role": hu["role"], "X-Host-Name": quote(hu["name"] or ""),
                   "X-Host-Username": hu["username"] or ""}
    if request.headers.get("content-type"):
        headers["Content-Type"] = request.headers["content-type"]
    body = await request.body() if request.method in ("POST", "PUT", "PATCH", "DELETE") else None
    try:
        r = await client().request(request.method, path, params=list(request.query_params.multi_items()),
                                   content=body, headers=headers)
    except httpx.HTTPError:
        return _err(503, "Facebook-агент сейчас недоступен, попробуйте через минуту")
    out = {k: v for k, v in r.headers.items() if k.lower() in PASS_HEADERS}
    return Response(content=r.content, status_code=r.status_code, headers=out)


def _down_page() -> str:
    return """<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light"><title>Facebook · KT Pilot</title>
<style>body{margin:0;background:#F3F5F8;color:#121826;font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
display:grid;place-items:center;min-height:100vh;padding:16px;text-align:center}a{color:#1A43A8;font-weight:600}</style></head>
<body><div><b>Facebook-агент перезапускается</b><p>Обновите страницу через минуту.</p><a href="/#home">‹ KT Pilot</a></div></body></html>"""
