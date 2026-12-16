"""Launching from the Mini App: one upload per creative, each campaign handed to the autopilot under its creative."""
import asyncio
import sqlite3

import httpx
import pytest

from app import access, autopilot, bot, bridge, cabinets, config, db, fbagent, keitaro, launch_api, launches
from tests.conftest import BUYER, OWNER

ACC, AD1, AD2 = "19046776", "1453011756649103", "26620996837582532"


class FakeFB:
    """FBTool as the batch sees it: the console lists campaigns, an upload makes one a moment later."""

    def __init__(self):
        self.campaigns = {AD1: {"111": {"name": "Old"}}, AD2: {}}
        self.uploads = {}
        self.launched = []
        self.fail_creative = ""
        self.next_id = 500

    async def live(self, account, ad_account):
        return {"campaigns": dict(self.campaigns.get(ad_account, {}))}

    async def stats(self, account, **_):
        # The real bridge supplies ad-account/campaign IDs and the ad's URL tags.
        return {"rows": [{"ad_account_id": u["spec"]["ad_accounts"][0], "campaign_id": u["cid"],
                          "url_tags": u["spec"].get("url_tags", "")}
                         for u in self.uploads.values() if u.get("cid")]}

    async def launch(self, spec):
        self.launched.append(spec)
        self.next_id += 1
        uid = str(2019000 + self.next_id)
        self.uploads[uid] = {"spec": spec, "polls": 0}
        return {"upload_id": uid, "dry_run": False}

    async def upload_info(self, uid):
        u = self.uploads[uid]
        u["polls"] += 1
        creative = u["spec"]["creatives"][0]
        if u["polls"] < 2:
            return {"tasks": [{"log": [{"text": "Загрузка видео"}]}], "finished": False, "failed": 0}
        if self.fail_creative and creative.endswith(self.fail_creative):
            return {"tasks": [{"status": "Ошибка: видео не прошло", "log": []}], "finished": True, "failed": 1}
        ad = u["spec"]["ad_accounts"][0]
        if "cid" not in u:
            self.next_id += 1
            u["cid"] = f"1202546{self.next_id}"
            self.campaigns[ad][u["cid"]] = {"name": "UZ // DemoOffer"}
        return {"tasks": [{"status": "Залито успешно", "log": [{"text": "Дублируем adset #2"}]}], "finished": True,
                "failed": 0}


@pytest.fixture
def fb(env, monkeypatch):
    access.touch_user(OWNER)
    cabinets.claim(OWNER["id"], ACC, AD1)
    cabinets.claim(OWNER["id"], ACC, AD2)
    f = FakeFB()
    async def presets():
        return [{"id":"239664","name":"UZ // DemoOffer [BUYER3]","geo":"38-65 UZ","objective":"OUTCOME_LEADS"}]
    monkeypatch.setattr(bridge, "presets", presets)
    for name in ("live", "launch", "upload_info", "stats"):
        monkeypatch.setattr(bridge, name, getattr(f, name))
    monkeypatch.setattr(bridge, "enabled", lambda: True)
    monkeypatch.setattr(launches, "POLL_SECONDS", 0)
    launches._running.clear()
    return f


def job(ad, name):
    return {"ad_account": ad, "creative": {"path": f"/data/media/{name}", "name": name},
            "spec": {"preset": "239664", "account": ACC, "ad_accounts": [ad], "link": "https://tracker.example.test/x",
                     "url_tags": "ad={{ad.id}}&pxl=1", "pixel": "1", "adsets": 3}}


def run_batch(jobs, user_id=OWNER["id"]):
    async def go():
        b = launches.start(ACC, 125, "UZ // DemoOffer [BUYER3]", jobs, user_id)
        await asyncio.gather(*list(launches._tasks))
        return launches.public(launches.get(b["id"]))
    return asyncio.run(go())


def test_which_creative_goes_where():
    c = [{"name": "a"}, {"name": "b"}, {"name": "c"}]
    assert [(a, x["name"]) for a, x in launches.pairs(["1"], c, "spread")] == [("1", "a"), ("1", "b"), ("1", "c")]
    assert len(launches.pairs(["1", "2", "3"], c, "spread")) == 3
    assert len(launches.pairs(["1", "2", "3"], c, "each")) == 9
    assert [a for a, _ in launches.pairs(["1", "2"], c[:1], "spread")] == ["1", "2"]


def test_every_creative_becomes_a_campaign_on_the_autopilot_under_its_name(fb, env):
    b = run_batch([job(AD1, "diabetes.mp4"), job(AD1, "doctor.mp4")])
    assert b["status"] == "done" and b["done"] == 2
    assert [s["creatives"] for s in fb.launched] == [["/data/media/diabetes.mp4"], ["/data/media/doctor.mp4"]]
    camps = {c["name"]: c for c in autopilot.managed_campaigns()}
    assert set(camps) == {"UZ // DemoOffer · diabetes", "UZ // DemoOffer · doctor"}
    assert "111" not in {c["campaign_id"] for c in camps.values()}          # what was there before is not ours
    assert all(c["keitaro_campaign_id"] == 125 for c in camps.values())
    assert all(r["resolved_at"] for r in db.q("SELECT * FROM fb_launches"))
    texts = [c.get("text", "") for c in env.tg.calls if c.get("method") == "sendMessage"]
    assert any("Запуск рекламы" in t and "на автопилоте" in t for t in texts)


def test_a_failed_upload_does_not_stop_the_rest(fb):
    fb.fail_creative = "bad.mp4"
    b = run_batch([job(AD1, "bad.mp4"), job(AD2, "good.mp4")])
    assert b["status"] == "partial"
    assert [j["status"] for j in b["jobs"]] == ["failed", "done"]
    assert "не прошло" in b["jobs"][0]["error"]
    assert [c["name"] for c in autopilot.managed_campaigns()] == ["UZ // DemoOffer · good"]


def test_one_batch_at_a_time_per_account(fb):
    async def go():
        launches.start(ACC, 125, "x", [job(AD1, "a.mp4")], OWNER["id"])
        with pytest.raises(launches.LaunchError, match="уже идёт запуск"):
            launches.start(ACC, 125, "x", [job(AD1, "b.mp4")], OWNER["id"])
        await asyncio.gather(*list(launches._tasks))
    asyncio.run(go())


def test_too_many_campaigns_at_once_are_refused(fb):
    async def go():
        with pytest.raises(launches.LaunchError, match="не больше"):
            launches.start(ACC, 125, "x", [job(AD1, f"{i}.mp4") for i in range(launches.MAX_CAMPAIGNS + 1)], 1)
    asyncio.run(go())


def test_a_batch_cut_by_a_restart_carries_on(fb):
    """2026-10-08: a deploy restarted the server mid-launch; upload 1 had gone to FBTool, 2 and 3 never started."""
    resumed_spec = launches.correlated_spec({**job(AD1, "a.mp4")["spec"], "creatives": ["/data/media/a.mp4"]})
    fb.uploads["2019681"] = {"spec": resumed_spec, "polls": 1}
    lid = autopilot.record_launch("2019681", ACC, [AD1], 125, {AD1: ["111"]}, OWNER["id"], False)
    db.exe("INSERT INTO fb_batches(id, account, keitaro_campaign_id, campaign_name, jobs, status, created_at, beat_at, created_by) "
           "VALUES (?,?,?,?,?,?,?,?,?)",
           ("cut", ACC, 125, "UZ // DemoOffer [BUYER3] quiz",
            db.jdump([{"n": 1, "ad_account": AD1, "creative": "a.mp4", "path": "/data/media/a.mp4", "status": "creating",
                       "upload_id": "2019681", "spec": resumed_spec},
                      {"n": 2, "ad_account": AD1, "creative": "b.mp4", "path": "/data/media/b.mp4", "status": "queued",
                       "spec": job(AD1, "b.mp4")["spec"]},
                      {"n": 3, "ad_account": AD1, "creative": "c.mp4", "path": "/data/media/c.mp4", "status": "uploading",
                       "spec": job(AD1, "c.mp4")["spec"]}]),
            "running", "2026-10-08T14:59:36", "2026-10-08T14:59:40", OWNER["id"]))

    async def go():
        assert launches.resume_stale() == ["cut"]
        assert launches.resume_stale() == []                      # already being carried on
        await asyncio.gather(*list(launches._tasks))
    asyncio.run(go())
    b = launches.public(launches.get("cut"))
    assert [j["status"] for j in b["jobs"]] == ["done", "done", "failed"]
    assert "задвоить" in b["jobs"][2]["error"]                     # cut while the wizard ran: a person checks
    names = sorted(c["name"] for c in autopilot.managed_campaigns())
    assert names == ["UZ // DemoOffer · a", "UZ // DemoOffer · b"]
    assert [s["creatives"] for s in fb.launched] == [["/data/media/b.mp4"]]   # only the one never sent


def test_a_live_batch_is_not_resumed_twice(fb):
    db.exe("INSERT INTO fb_batches(id, account, keitaro_campaign_id, jobs, status, created_at, beat_at) "
           "VALUES (?,?,?,?,?,?,?)", ("fresh", ACC, 125, "[]", "running", "2026-10-08T15:00:00",
                                      autopilot._iso(autopilot._now_msk())))

    async def go():
        assert launches.resume_stale() == []
    asyncio.run(go())


def test_the_fallback_never_takes_back_deleted_or_known_campaigns(fb, monkeypatch):
    """2026-10-08: the statistics still listed three deleted campaigns, and the fallback put them back on the autopilot."""
    from datetime import timedelta as td
    autopilot.manage("deleted1", ACC, AD1, "old", 125, managed=False)
    fb.campaigns[AD1].update({"deleted1": {"name": "UZ // DemoOffer"}, "brandnew": {"name": "UZ // DemoOffer"},
                              "gone": {"name": "x", "status": "DELETED"}})
    old = autopilot._iso(autopilot._now_msk() - td(minutes=30))
    db.exe("INSERT INTO fb_launches(upload_id, account, ad_accounts, keitaro_campaign_id, campaigns_before, created_at, "
           "dry_run) VALUES (?,?,?,?,?,?,0)", ("9", ACC, db.jdump([AD1]), 125, db.jdump({AD1: ["111"]}), old))
    # An old snapshot alone proves no relationship to this upload, even if only one campaign is new.
    assert asyncio.run(autopilot.resolve_launches()) == []
    assert not autopilot.managed_campaigns()


def test_a_fresh_launch_is_left_to_its_batch(fb):
    db.exe("INSERT INTO fb_launches(upload_id, account, ad_accounts, keitaro_campaign_id, campaigns_before, created_at, "
           "dry_run) VALUES (?,?,?,?,?,?,0)", ("8", ACC, db.jdump([AD1]), 125, db.jdump({AD1: ["111"]}),
                                               autopilot._iso(autopilot._now_msk())))
    fb.campaigns[AD1]["brandnew"] = {"name": "UZ // DemoOffer"}
    assert asyncio.run(autopilot.resolve_launches()) == []


def test_reading_a_running_batch_from_another_process_leaves_it_alone(fb):
    """2026-10-08: a diagnostic script read the batch while the app was uploading and marked it «прерван»."""
    db.exe("INSERT INTO fb_batches(id, account, keitaro_campaign_id, jobs, status, created_at) VALUES (?,?,?,?,?,?)",
           ("live", ACC, 125, db.jdump([{"n": 1, "ad_account": AD1, "creative": "a.mp4", "status": "creating"}]),
            "running", "2026-10-08T08:17:49"))
    launches._running.clear()                                      # this process does not run it
    launches.public(launches.get("live"))
    assert db.one("SELECT status FROM fb_batches WHERE id='live'")["status"] == "running"


def test_the_bundle_is_picked_by_product_not_only_by_geo():
    presets = [{"id": "1", "name": "Прогрев - Uz", "objective": "PAGE_LIKES", "geo": "20-65 UZ"},
               {"id": "2", "name": "UZ // Kardiazan", "objective": "OUTCOME_LEADS", "geo": "38-65 UZ"},
               {"id": "3", "name": "UZ // DemoOffer [BUYER3]", "objective": "OUTCOME_LEADS", "geo": "38-65 UZ"},
               {"id": "4", "name": "PL // Prostamen", "objective": "OUTCOME_LEADS", "geo": "39-65 PL"}]
    assert launch_api.pick_preset(presets, ["UZ"], "UZ // DemoOffer [BUYER3] - main") == "3"
    assert launch_api.pick_preset(presets, ["UZ"], "UZ // Something new") == ""      # ask rather than guess
    assert launch_api.pick_preset(presets, ["PL"], "PL // whatever") == ""            # geo alone cannot identify a product


def test_a_campaign_takes_the_bundle_of_its_last_launch_then_its_offers_then_geo(env):
    """Owner, 2026-10-16: bundles per geo and offer, filled in by themselves wherever that is possible."""
    presets = [{"id": "3", "name": "UZ // DemoOffer [BUYER3]", "objective": "OUTCOME_LEADS", "geo": "38-65 UZ"},
               {"id": "5", "name": "UZ // DemoOffer quiz", "objective": "OUTCOME_LEADS", "geo": "25-54 UZ"},
               {"id": "7", "name": "UZ // Kardiazan", "objective": "OUTCOME_LEADS", "geo": "38-65 UZ"}]
    prep = {"campaign": {"id": 125, "name": "UZ // DemoOffer main"}, "geo": {"codes": ["UZ"]},
            "offers": [{"id": 77, "name": "DemoOffer UZ"}]}
    assert launch_api.choose_preset(presets, prep) == ("", "")        # two DemoOffer bundles: no guess
    launch_api.remember_offer_preset(prep["offers"], "5")
    other = {**prep, "campaign": {"id": 140, "name": "UZ // DemoOffer buyer2"}}
    assert launch_api.choose_preset(presets, other) == ("5", "как в прошлых запусках этого оффера")
    db.exe("INSERT INTO fb_batches(id, account, keitaro_campaign_id, campaign_name, jobs, status, created_at) "
           "VALUES ('b1', ?, 125, 'x', ?, 'done', '2026-10-16T08:00:00')",
           (ACC, db.jdump([{"status": "done", "spec": {"preset": "3"}}])))
    assert launch_api.choose_preset(presets, prep) == ("3", "как в прошлом запуске этой кампании")
    gone = [p for p in presets if p["id"] != "3"]                     # the bundle was deleted in FBTool since
    assert launch_api.choose_preset(gone, prep) == ("5", "как в прошлых запусках этого оффера")


# ---------------------------------------------------------------- the bot, once Facebook runs through FBTool

def test_the_old_meta_agent_steps_aside_when_fbtool_is_connected(env, monkeypatch):
    monkeypatch.setattr(fbagent, "enabled", lambda: True)
    monkeypatch.setattr(bridge, "enabled", lambda: True)
    assert not fbagent.active()
    monkeypatch.setattr(bridge, "enabled", lambda: False)
    assert fbagent.active()


def test_launch_and_status_commands_open_the_new_screens(env, monkeypatch):
    monkeypatch.setattr(bridge, "enabled", lambda: True)
    autopilot.manage("c1", ACC, AD1, "UZ // DemoOffer · doctor", 125)
    db.exe("INSERT INTO fb_adsets(adset_id, campaign_id, account, name) VALUES ('as1','c1',?, 'UZ // DemoOffer - 1')",
           (ACC,))
    autopilot.journal("check", None, adset_id="as1", campaign_id="c1", status="ACTIVE", spend=0.86, leads=4,
                      cpl=0.215)
    asyncio.run(bot.fb_command(OWNER["id"], "/launch", True, 1))
    asyncio.run(bot.fb_command(OWNER["id"], "/status", True, 2))
    sent = [c for c in env.tg.calls if c.get("method") == "sendMessage"]
    assert "Запуск рекламы" in sent[0]["text"] and "launch" in str(sent[0]["reply_markup"])
    assert "doctor" in sent[1]["text"] and "адсет 1" in sent[1]["text"] and "$0.86" in sent[1]["text"]
    asyncio.run(bot.fb_command(OWNER["id"], "/proposals", True, 3))
    assert "Вопросов от автопилота нет" in [c for c in env.tg.calls if c.get("method") == "sendMessage"][-1]["text"]


def test_a_running_batch_shows_its_pulse(fb):
    """The Mini App shows how long ago the batch last moved, so a stuck one is visible."""
    async def go():
        b = launches.start(ACC, 125, "x", [job(AD1, "a.mp4")], OWNER["id"])
        assert b["quiet_seconds"] is not None and b["quiet_seconds"] < 5
        await asyncio.gather(*list(launches._tasks))
    asyncio.run(go())
    row = db.one("SELECT beat_at FROM fb_batches")
    assert row["beat_at"]



def test_the_fallback_names_a_late_campaign_after_its_creative(fb):
    """2026-10-09: FBTool held the sixth upload past the batch's wait; the fallback took it as a bare «UZ // DemoOffer»."""
    from datetime import timedelta as td
    old = autopilot._iso(autopilot._now_msk() - td(minutes=30))
    spec = launches.correlated_spec({**job(AD1, "11_lime_uniq.jpg")["spec"],
                                     "creatives": ["/data/media/11_lime_uniq.jpg"]})
    fb.uploads["2020145"] = {"spec": spec, "polls": 2, "cid": "late1"}
    db.exe("INSERT INTO fb_batches(id, account, keitaro_campaign_id, jobs, status, created_at) VALUES (?,?,?,?,?,?)",
           ("late", ACC, 125, db.jdump([{"n": 1, "ad_account": AD1, "creative": "11_lime_uniq.jpg", "status": "done",
                                         "upload_id": "2020145", "spec": spec,
                                         "note": "FBTool ещё создаёт кампанию"}]), "done", old))
    db.exe("INSERT INTO fb_launches(upload_id, account, ad_accounts, keitaro_campaign_id, campaigns_before, created_at, "
           "dry_run) VALUES (?,?,?,?,?,?,0)", ("2020145", ACC, db.jdump([AD1]), 125, db.jdump({AD1: ["111"]}), old))
    fb.campaigns[AD1]["late1"] = {"name": "UZ // DemoOffer"}
    assert asyncio.run(autopilot.resolve_launches()) == ["late1"]
    assert db.one("SELECT name FROM fb_campaigns WHERE campaign_id='late1'")["name"] == "UZ // DemoOffer · 11_lime_uniq"
    assert launches.get("late")["jobs"][0]["campaign_ids"] == ["late1"]


@pytest.fixture
def bulk(fb, monkeypatch):
    ads = [str(7000 + i) for i in range(15)]
    for ad in ads:
        cabinets.claim(OWNER["id"], ACC, ad, f"Кабинет {ad}")
        fb.campaigns[ad] = {}
    body = {"account": ACC, "campaign_id": 2, "preset": "239664", "ad_accounts": ads,
            "budget": 9, "adsets": 3, "start_active": False, "preview": True}
    original = bridge.presets
    pixel_calls = []

    async def presets():
        return [{**(await original())[0], "name": "UZ // Test [TEAM_A]"}]

    async def ensure_pixel(account, ad, caller):
        pixel_calls.append((account, ad, caller))
        return {"pixel": "123456789"}

    monkeypatch.setattr(bridge, "presets", presets)
    monkeypatch.setattr(bridge, "ensure_pixel", ensure_pixel)
    return body, pixel_calls


def bulk_body(bulk, size, **overrides):
    return {**bulk[0], "creatives": [{"id": f"c{i}", "path": f"/media/c{i}.jpg", "name": f"c{i}.jpg"}
                                     for i in range(size)], **overrides}


def miniapp_client(user=OWNER):
    from app.main import app
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://miniapp.test/api/fb/",
                             headers={"X-Init-Data": access.sign_init_data(user, config.settings.bot_token)})


@pytest.mark.parametrize(("creative_count", "sizes"), [(1, [12, 3]), (3, [12, 12, 12, 9])])
def test_bulk_confirmation_persists_and_runs_sequential_chunks(fb, bulk, monkeypatch, creative_count, sizes):
    async def go():
        seen = []

        async def launch(spec):
            active = db.q("SELECT parent_plan_id,chunk_index FROM fb_batches WHERE account=? AND status='running'",
                          (ACC,))
            assert len(active) == 1
            assert launches.running_for(ACC)["chunk_index"] == active[0]["chunk_index"]
            assert (ACC, spec["ad_accounts"][0], f"tg:{OWNER['id']}") in bulk[1]
            assert spec["pixel"] == "123456789"
            seen.append(active[0]["chunk_index"])
            return await fb.launch(spec)

        monkeypatch.setattr(bridge, "launch", launch)
        async with miniapp_client() as client:
            body = bulk_body(bulk, creative_count, mode="each")
            r = await client.post("launch", json=body)
            assert r.status_code == 200, r.text
            plan = r.json()
            assert not bulk[1] and not fb.launched and not db.q("SELECT id FROM fb_batches")
            assert plan["total_campaigns"] == sum(sizes) and plan["chunk_count"] == len(sizes)
            assert plan["chunk_size"] == 12 and not plan["cyclic_reuse"]
            assert plan["estimated_total_budget"] == 27 * sum(sizes)
            assert [(p["ad_account_id"], p["creative_id"]) for p in plan["pairs"]] == [
                (ad, creative["id"]) for creative in body["creatives"] for ad in body["ad_accounts"]]
            assert all(p["estimated_daily_budget"] == 27 and p["ad_account_name"].startswith("Кабинет ")
                       for p in plan["pairs"])
            confirm = {**body, "preview": False, "plan_id": plan["plan_id"]}
            r = await client.post("launch", json=confirm)
            assert r.status_code == 200, r.text
            assert [c["total"] for c in r.json()["progress"]["chunks"]] == sizes
            assert db.one("SELECT COUNT(*) AS n FROM fb_launch_jobs")["n"] == sum(sizes)
            assert (await client.post("launch", json={**confirm, "budget": 10})).status_code == 409
            repeat = await client.post("launch", json=confirm)
            assert repeat.json()["batch"]["id"] == r.json()["batch"]["id"]
            await asyncio.gather(*list(launches._tasks))
            summary = (await client.get("launch-plan/" + plan["plan_id"])).json()
            assert summary["status"] == "done" and summary["stage_counts"]["attached"] == sum(sizes)
            assert summary["requires_verification"] == 0
            assert [c["done"] for c in summary["chunks"]] == sizes
            assert seen == [i for i, size in enumerate(sizes, 1) for _ in range(size)]
            assert db.one("SELECT COUNT(DISTINCT job_key) AS n FROM fb_launch_jobs WHERE stage_status='attached' "
                          "AND submitted_at IS NOT NULL AND reconciled_at IS NOT NULL")["n"] == sum(sizes)
            listed = (await client.get("batches?limit=1")).json()
            assert listed["plans"][0]["stage_counts"] == summary["stage_counts"]
            assert listed["batches"][0]["parent_plan_id"] == plan["plan_id"]

    asyncio.run(go())


def test_spread_and_explicit_pairs_preview_the_actual_mapping(fb, bulk):
    async def go():
        async with miniapp_client() as client:
            for ads, n, total in [(bulk[0]["ad_accounts"], 3, 15), (bulk[0]["ad_accounts"][:2], 4, 4)]:
                body = bulk_body(bulk, n, mode="spread", ad_accounts=ads)
                r = await client.post("launch", json=body)
                assert r.status_code == 200, r.text
                plan = r.json()
                assert plan["cyclic_reuse"] and plan["cyclic_note"] and plan["total_campaigns"] == total
                assert [(p["ad_account_id"], p["creative_id"]) for p in plan["pairs"]] == [
                    (ads[i % len(ads)], f"c{i % n}") for i in range(total)]
            explicit = [{"ad_account_id": bulk[0]["ad_accounts"][14], "creative_id": "c2"},
                        {"ad_account_id": bulk[0]["ad_accounts"][0], "creative_id": "c0"}]
            r = await client.post("launch", json=bulk_body(bulk, 3, pairs=explicit))
            assert r.status_code == 200, r.text
            plan = r.json()
            assert plan["mode"] == "pairs" and not plan["cyclic_reuse"]
            assert [{k: p[k] for k in ("ad_account_id", "creative_id")} for p in plan["pairs"]] == explicit
        assert not bulk[1]

    asyncio.run(go())


def test_rejected_preflight_has_no_external_calls(fb, bulk, monkeypatch):
    access.touch_user(BUYER)
    access.set_role(BUYER["id"], "buyer", [4], OWNER["id"])
    buyer_ad = "888"
    cabinets.claim(BUYER["id"], ACC, buyer_ad)

    async def unexpected(*args, **kwargs):
        pytest.fail(f"Preflight used external I/O: {args!r}")

    monkeypatch.setattr(keitaro, "campaign", unexpected)
    for method in ("presets", "pages", "ensure_pixel", "launch"):
        monkeypatch.setattr(bridge, method, unexpected)

    async def go():
        async with miniapp_client() as client:
            r = await client.post("launch", json=bulk_body(bulk, 5))
            assert r.status_code == 409 and r.json()["conflicts"][0]["severity"] == "error"
        async with miniapp_client(BUYER) as client:
            r = await client.post("launch", json=bulk_body(bulk, 1, ad_accounts=[buyer_ad], pairs=[
                {"ad_account_id": bulk[0]["ad_accounts"][0], "creative_id": "c0"}]))
            assert r.status_code == 403
        assert not db.q("SELECT id FROM fb_launch_plans") and not fb.launched

    asyncio.run(go())


def test_restart_reconciles_lost_receipt_before_running_remaining_chunks(fb, bulk, monkeypatch):
    async def go():
        sent = asyncio.Event()

        async def lose_response(spec):
            res = await fb.launch(spec)
            await fb.upload_info(res["upload_id"])
            await fb.upload_info(res["upload_id"])
            sent.set()
            await asyncio.Future()

        monkeypatch.setattr(bridge, "launch", lose_response)
        async with miniapp_client() as client:
            body = bulk_body(bulk, 1)
            preview = (await client.post("launch", json=body)).json()
            r = await client.post("launch", json={**body, "preview": False, "plan_id": preview["plan_id"]})
            assert r.status_code == 200, r.text
            await sent.wait()
            tasks = list(launches._tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            first = r.json()["batch"]["id"]
            row = db.one("SELECT * FROM fb_launch_jobs WHERE batch_id=? AND slot_index=1", (first,))
            assert row["stage_status"] == "submitted" and row["submitted_at"] and not row["upload_id"]
            db.exe("UPDATE fb_batches SET beat_at='2026-10-01T00:00:00' WHERE id=?", (first,))
            db.reset()
            monkeypatch.setattr(bridge, "launch", fb.launch)
            assert launches.resume_stale() == [first]
            await asyncio.gather(*list(launches._tasks))
            assert [s["ad_accounts"][0] for s in fb.launched] == body["ad_accounts"]
            saved = (await client.get("launch-plan/" + preview["plan_id"])).json()
            assert [c["total"] for c in saved["chunks"]] == [12, 3]
            recovered = saved["chunks"][0]["jobs"][0]
            assert recovered["stage_status"] == "requires_verification" and recovered["campaign_ids"]
            assert recovered["reconciled_at"] and recovered["job_key"] == row["job_key"]
            assert saved["stage_counts"]["attached"] == 14 and saved["requires_verification"] == 1

    asyncio.run(go())


@pytest.mark.parametrize("problem", ["session", "timeout", "missing_receipt", "missing_correlation"])
def test_bulk_uncertain_outcomes_never_attach(fb, bulk, monkeypatch, problem):
    async def go():
        async def launch(spec):
            if problem == "timeout":
                raise TimeoutError
            if problem == "missing_receipt":
                return {"ok": True}
            return await fb.launch(spec)

        async def upload_info(upload_id):
            if problem == "session":
                raise bridge.NeedSession("Сессия истекла")
            if problem == "missing_correlation":
                return {"finished": True, "failed": 0}
            return await fb.upload_info(upload_id)

        monkeypatch.setattr(bridge, "launch", launch)
        monkeypatch.setattr(bridge, "upload_info", upload_info)
        async with miniapp_client() as client:
            body = bulk_body(bulk, 1)
            plan = (await client.post("launch", json=body)).json()
            r = await client.post("launch", json={**body, "preview": False, "plan_id": plan["plan_id"]})
            assert r.status_code == 200, r.text
            await asyncio.gather(*list(launches._tasks))
            summary = (await client.get("launch-plan/" + plan["plan_id"])).json()
            first = summary["chunks"][0]["jobs"][0]
            assert first["stage_status"] == "requires_verification" and first["verification_reason"]
            assert first["status"] not in ("attached", "done", "success")
            assert not autopilot.managed_campaigns()
            assert summary["stage_counts"]["attached"] == 0
            if problem == "session":
                assert len(fb.launched) == 1 and summary["stage_counts"]["cancelled"] == 14

    asyncio.run(go())


def test_bridge_launch_timeout_is_bounded_and_never_retried(env, monkeypatch):
    calls = []

    async def handler(request):
        calls.append(request.method)
        await asyncio.Future()

    monkeypatch.setattr(bridge, "transport", httpx.MockTransport(handler))
    monkeypatch.setattr(bridge, "LAUNCH_REQUEST_SECONDS", 0.01, raising=False)
    monkeypatch.setattr(config.settings, "bridge_url", "http://bridge.test")
    monkeypatch.setattr(config.settings, "bridge_secret", "test")

    async def go():
        await bridge.reset_client()
        try:
            with pytest.raises(bridge.BridgeError, match="время"):
                await asyncio.wait_for(bridge.launch({}), 0.5)
        finally:
            await bridge.reset_client()
        assert calls == ["POST"]

    asyncio.run(go())


def test_old_batch_schema_upgrades_without_losing_jobs(env, tmp_path, monkeypatch):
    old = str(tmp_path / "old.db")
    original_jobs = '[{"status":"done","campaign_ids":["123"]}]'
    with sqlite3.connect(old) as conn:
        conn.execute("CREATE TABLE fb_batches(id TEXT PRIMARY KEY, account TEXT, keitaro_campaign_id INTEGER, "
                     "campaign_name TEXT, jobs TEXT, status TEXT, created_by INTEGER, created_at TEXT, finished_at TEXT)")
        conn.execute("INSERT INTO fb_batches(id, jobs, status) VALUES ('legacy', ?, 'done')", (original_jobs,))
    db.reset()
    monkeypatch.setattr(config.settings, "db_path", old)
    try:
        for _ in range(2):
            row = db.one("SELECT jobs,parent_plan_id,chunk_index,chunk_total FROM fb_batches WHERE id='legacy'")
            assert row == {"jobs": original_jobs, "parent_plan_id": None, "chunk_index": 1, "chunk_total": 1}
            assert {r["name"] for r in db.q("PRAGMA table_info(fb_launch_jobs)")} >= {
                "job_key", "stage_status", "verification_reason", "submitted_at", "reconciled_at", "upload_id"}
            db.reset()
    finally:
        db.reset()


def test_confirmed_failure_does_not_block_later_chunks(fb, bulk, monkeypatch):
    async def go():
        async def upload_info(upload_id):
            if fb.uploads[upload_id]["spec"]["ad_accounts"][0] == bulk[0]["ad_accounts"][0]:
                return {"finished": True, "failed": 1, "tasks": [{"failed": True, "error": "Видео отклонено"}]}
            return await fb.upload_info(upload_id)

        monkeypatch.setattr(bridge, "upload_info", upload_info)
        async with miniapp_client() as client:
            body = bulk_body(bulk, 1)
            plan = (await client.post("launch", json=body)).json()
            r = await client.post("launch", json={**body, "preview": False, "plan_id": plan["plan_id"]})
            assert r.status_code == 200, r.text
            await asyncio.gather(*list(launches._tasks))
            parent = (await client.get("launch-plan/" + plan["plan_id"])).json()
            assert parent["status"] == "partial"
            assert [c["status"] for c in parent["chunks"]] == ["partial", "done"]
            assert parent["stage_counts"]["failed"] == 1 and parent["stage_counts"]["attached"] == 14
            assert len(fb.launched) == 15 and len(autopilot.managed_campaigns()) == 14

    asyncio.run(go())


def test_upload_poll_deadline_caps_a_hung_read(fb, monkeypatch):
    async def stalled(upload_id):
        await asyncio.Future()

    monkeypatch.setattr(bridge, "upload_info", stalled)
    monkeypatch.setattr(launches, "UPLOAD_TIMEOUT_MIN", 0.01)
    b = run_batch([job(AD1, "hung.mp4")])
    assert b["done"] == 0 and b["requires_verification"] == 1
    j = b["jobs"][0]
    assert j["upload_id"] and j["stage_status"] == "requires_verification"
    assert not autopilot.managed_campaigns()
