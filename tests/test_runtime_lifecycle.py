import asyncio
from contextlib import suppress

import httpx

from app import config,main,scheduler,autopilot,telegram


def request_health():
    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),base_url='http://test') as client:
            return await client.get('/health')
    return asyncio.run(go())


def test_health_rejects_web_only_process_when_background_is_expected(env,monkeypatch):
    monkeypatch.setattr(config.settings,'background',True)
    monkeypatch.setattr(main.app.state,'startup_complete',False,raising=False)
    response=request_health()
    assert response.status_code==503
    assert response.json()['ok'] is False


def test_explicit_background_disabled_keeps_read_only_web_health(env,monkeypatch):
    monkeypatch.setattr(config.settings,'background',False)
    response=request_health()
    assert response.status_code==200 and response.json()['ok'] is True


def test_lifecycle_starts_and_stops_independent_autopilot_loop(env,monkeypatch):
    monkeypatch.setattr(config.settings,'background',True)
    started=set();stopped=set()
    async def wait(name):
        started.add(name)
        try:await asyncio.Event().wait()
        finally:stopped.add(name)
    async def identity():return None
    monkeypatch.setattr(main,'init_bot',identity)
    monkeypatch.setattr(main,'_sync_cabinets',lambda:wait('sync'))
    monkeypatch.setattr(scheduler,'loop',lambda:wait('reports'))
    monkeypatch.setattr(scheduler,'autopilot_loop',lambda:wait('autopilot'),raising=False)
    async def run():
        async with main.lifespan(main.app):
            await asyncio.sleep(0)
            assert {'reports','autopilot'}<=started
            assert (await main.health())['ok']
        await asyncio.sleep(0)
        assert {'reports','autopilot','sync'}<=stopped
    asyncio.run(run())


def test_critical_loop_runs_while_reporting_loop_is_blocked(env,monkeypatch):
    assert hasattr(scheduler,'autopilot_loop')
    checked=[]
    async def no_wait(_):await original_sleep(0)
    async def check():checked.append(True)
    original_sleep=asyncio.sleep
    monkeypatch.setattr(autopilot,'enabled',lambda:True)
    monkeypatch.setattr(autopilot,'tick',check)
    monkeypatch.setattr(scheduler.asyncio,'sleep',no_wait)
    async def run():
        task=asyncio.create_task(scheduler.autopilot_loop())
        for _ in range(6):await original_sleep(0)
        task.cancel()
        with suppress(asyncio.CancelledError):await task
        assert checked
    asyncio.run(run())
