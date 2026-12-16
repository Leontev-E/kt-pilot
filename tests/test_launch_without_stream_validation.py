"""Stream configuration does not decide whether a Mini App launch may proceed."""
import asyncio

import pytest
from fastapi.testclient import TestClient

from app import access, bridge, cabinets, db, launcher, launches
from tests.conftest import OWNER
from tests.test_cabinets import head


@pytest.mark.parametrize("configuration", ["configured", "disabled", "empty"])
def test_campaign_preparation_does_not_validate_streams(env, configuration):
    if configuration == "disabled":
        for stream in env.kt.streams.values():
            stream["state"] = "disabled"
    elif configuration == "empty":
        env.kt.streams.clear()

    result = asyncio.run(launcher.prepare(2))

    assert result["can_launch"] is True
    assert "check" not in result
    assert result["campaign"]["id"] == 2
    assert result["geo"]["codes"] == ["UZ"]
    assert result["buyer"] == "team_a"
    assert bool(result["offers"]) == (configuration != "empty")
    assert not env.kt.puts


@pytest.mark.parametrize("preview", [True, False])
@pytest.mark.parametrize("empty_streams", [False, True])
def test_launch_preview_and_queue_ignore_stream_configuration(env, monkeypatch, preview, empty_streams):
    from app.main import app

    if empty_streams:
        env.kt.streams.clear()
    access.touch_user(OWNER)
    db.set_setting("write_enabled", "1")
    cabinets.claim(OWNER["id"], "19046776", "777")
    queued = []

    async def pixel(*args):
        pytest.fail("Only the worker may resolve the pixel")

    async def granted(*args):
        return {}

    async def presets():
        return [{"id":"test-preset","name":"UZ // Test [TEAM_A]","geo":"25-65 UZ","objective":"OUTCOME_LEADS"}]

    def start(*args):
        queued.append(args)
        return {"id": "test-batch"}

    monkeypatch.setattr(bridge, "enabled", lambda: True)
    monkeypatch.setattr(bridge, "ensure_pixel", pixel)
    monkeypatch.setattr(bridge, "set_granted", granted)
    monkeypatch.setattr(bridge, "presets", presets)
    monkeypatch.setattr(launches, "start", start)

    with TestClient(app) as client:
        body = {
            "account": "19046776", "ad_accounts": ["777"], "campaign_id": 2,
            "creatives": [{"path": "/test.jpg", "name": "test.jpg"}],
            "preset": "test-preset", "preview": True,
        }
        response = client.post("/api/fb/launch", headers=head(OWNER), json=body)
        assert response.status_code == 200, response.json()
        if not preview:
            response = client.post("/api/fb/launch", headers=head(OWNER), json={
                **body, "preview": False, "plan_id": response.json()["plan_id"],
            })

    assert response.status_code == 200, response.json()
    plan = response.json() if preview else response.json()["plan"]
    assert plan["can_launch"] is True
    assert "check" not in plan
    assert plan["spec"]["pixel"] == ""
    assert len(plan["pairs"]) == 1
    assert plan["pairs"][0]["pixel_pending"] is True
    assert len(queued) == (0 if preview else 1)
    if queued:
        job, = queued[0][3]
        assert job["pixel_pending"] is True
        assert job["spec"]["pixel"] == ""
    assert not env.kt.puts
