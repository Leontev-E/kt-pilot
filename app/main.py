"""FastAPI app: Telegram webhook, Mini App API and static files, background scheduler."""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import api, bot, bridge, config, db, fbagent, keitaro, launch_api, rule_preset_api, scheduler, setup, telegram, winner_api, winner_launches, copy_api, campaign_copies
from . import autorule_api, bulka_api

WEB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
_log = logging.getLogger(__name__)


async def init_bot() -> None:
    if config.settings.bot_username and not telegram.bot_username:
        telegram.bot_username = config.settings.bot_username
    # retried by the scheduler and by the next update if Telegram is out of reach right at the start
    await bot.ensure_identity()
    if config.settings.auto_set_webhook and config.settings.public_url and config.settings.webhook_secret:
        try:
            await setup.main(dry=False)
        except Exception as exc:  # noqa: BLE001 - non-fatal on startup
            _log.warning("auto_set_webhook failed: %s", exc)


async def _poll_updates() -> None:
    """Optional Telegram long-polling loop (BOT_POLLING=1) when HTTPS webhook is unavailable."""
    offset = 0
    while True:
        try:
            updates = await telegram.api("getUpdates", offset=offset, timeout=25,
                                         allowed_updates=["message", "callback_query", "my_chat_member"]) or []
            for upd in updates:
                uid = int(upd.get("update_id") or 0)
                if uid >= offset:
                    offset = uid + 1
                await bot.handle_update(upd)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - keep polling alive
            _log.warning("bot polling error: %s", exc)
            await asyncio.sleep(3)


async def _sync_cabinets() -> None:
    """The bridge learns which FBTool accounts the team's cabinets are in; a bridge still starting is tried again."""
    from . import bridge, cabinets
    if not bridge.enabled():
        return
    for wait in (0, 30, 120, 600):
        await asyncio.sleep(wait)
        try:
            await cabinets.sync()
            return
        except bridge.BridgeError:
            continue


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.startup_complete = False
    app.state.background_task = None
    app.state.autopilot_task = None
    tasks = []
    try:
        db.conn()
        autorule_api.ensure_autorule_cache_tables()
        api.recover_jobs()
        winner_launches.tables()
        campaign_copies.tables()
        from . import cabinets
        cabinets.seed()
        tasks.append(asyncio.create_task(_sync_cabinets()))
        if config.settings.bot_token:
            await init_bot()
            if config.settings.bot_polling:
                tasks.append(asyncio.create_task(_poll_updates()))
        if config.settings.background:
            app.state.background_task = asyncio.create_task(scheduler.loop())
            app.state.autopilot_task = asyncio.create_task(scheduler.autopilot_loop())
            tasks.extend([app.state.background_task, app.state.autopilot_task])
        app.state.startup_complete = True
        yield
    finally:
        app.state.startup_complete = False
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await api.stop_jobs()
        await winner_launches.stop()
        await campaign_copies.stop()
        await keitaro.reset_client()
        await telegram.reset_client()
        await bridge.reset_client()
        await fbagent.reset_client()


app = FastAPI(title="KT Pilot", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(api.router)
app.include_router(launch_api.router)
app.include_router(bulka_api.router)
app.include_router(rule_preset_api.router)
app.include_router(winner_api.router)
app.include_router(copy_api.router)
app.include_router(fbagent.router)
app.include_router(autorule_api.router)


@app.post("/tg/{secret}")
async def webhook(secret: str, request: Request,
                  x_telegram_bot_api_secret_token: str = Header(default="")):
    s = config.settings.webhook_secret
    if not s or not hmac.compare_digest(secret, s) or not hmac.compare_digest(x_telegram_bot_api_secret_token, s):
        raise HTTPException(403, "forbidden")
    update = await request.json()
    bot.spawn(bot.handle_update(update))
    return {"ok": True}


@app.get("/health")
async def health():
    db.one("SELECT 1 AS ok")
    if config.settings.background:
        tasks = [getattr(app.state, name, None) for name in ('background_task', 'autopilot_task')]
        if not getattr(app.state, 'startup_complete', False) or any(task is None or task.done() for task in tasks):
            return JSONResponse({'ok': False, 'bot': telegram.bot_username,
                                 'error': 'background_not_running'}, status_code=503)
    return {"ok": True, "bot": telegram.bot_username}


@app.get("/dl/{token}")
async def dl(token: str):
    return api.download(token)


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    if isinstance(exc.detail, dict) and 'message' in exc.detail:
        return JSONResponse({'error': exc.detail['message'], **{k: v for k, v in exc.detail.items() if k != 'message'}},
                            status_code=exc.status_code)
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)


if os.path.isdir(os.path.join(WEB, "assets")):
    app.mount("/assets", StaticFiles(directory=os.path.join(WEB, "assets")), name="assets")


@app.get("/")
async def index():
    return FileResponse(os.path.join(WEB, "index.html"), headers={"Cache-Control": "no-cache"})
