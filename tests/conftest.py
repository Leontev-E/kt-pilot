import asyncio
import os
import sys
import tempfile

import httpx
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update({
    "BOT_TOKEN": "123456:TEST_TOKEN", "GROUP_CHAT_ID": "-1001000000001", "WEBHOOK_SECRET": "whsecret",
    "PUBLIC_URL": "https://pilot.example", "KEITARO_URL": "https://kt.example", "KEITARO_API_KEY": "k",
    "LLM_KEY": "llm", "FBTOOL_KEY": "fbk", "OWNER_TG_IDS": "100000001", "BACKGROUND_TASKS": "0", "LLM_MODEL": "gpt-4o-mini", "LLM_FALLBACK_MODEL": "gpt-4o", "BULKA_BASE_URL": "https://bulka.example.test/api", "TEAM_NAME": "TEAM_A",
    "DB_PATH": os.path.join(tempfile.mkdtemp(), "t.db"),
})

from app import bot, config, db, fbtool, keitaro, llm, telegram  # noqa: E402

from tests.fakes import FakeFBTool, FakeKeitaro, FakeLLM, FakeTelegram  # noqa: E402

OWNER = {"id": 100000001, "first_name": "Owner", "username": "owner_demo"}
BUYER = {"id": 5001, "first_name": "Тимур", "username": "timur"}
BUYER2 = {"id": 5002, "first_name": "Alex", "username": "buyer2"}


@pytest.fixture
def env(tmp_path):
    config.reload()
    config.settings.db_path = str(tmp_path / "pilot.db")
    db.reset()
    db.conn()
    kt, tg, ai, fb = FakeKeitaro(), FakeTelegram(), FakeLLM(), FakeFBTool()
    keitaro.transport = httpx.MockTransport(kt.handler)
    telegram.transport = httpx.MockTransport(tg.handler)
    llm.transport = httpx.MockTransport(ai.handler)
    fbtool.transport = httpx.MockTransport(fb.handler)
    asyncio.run(keitaro.reset_client())
    asyncio.run(telegram.reset_client())
    telegram.bot_username = "demo_pilot_bot"
    bot.bot_id = 9000000001
    bot._inflight.clear()
    bot._confirm.clear()

    class E:
        pass
    e = E()
    e.kt, e.tg, e.ai, e.fb = kt, tg, ai, fb
    yield e
    asyncio.run(keitaro.reset_client())
    asyncio.run(telegram.reset_client())


def run(coro):
    return asyncio.run(_with_fresh_clients(coro))


async def _with_fresh_clients(coro):
    # httpx clients are bound to the loop they were created on
    keitaro._client = None
    telegram._client = None
    try:
        return await coro
    finally:
        await keitaro.reset_client()
        await telegram.reset_client()
