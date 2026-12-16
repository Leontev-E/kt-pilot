"""Offline regression cases for the launch/autopilot audit."""
import asyncio
from datetime import timedelta

import pytest

from app import access, autopilot, bridge, cabinets, db, keitaro, launches
from app import launcher
from app import rules as R
from tests.conftest import BUYER, OWNER
from tests.test_autopilot import ACC, AD, CAMP, ap, asking, run
from tests.test_launches import AD1, AD2, fb, job, run_batch


def writes(f):
    return [c for c in f.calls if c[0] in ("status", "copy", "delete")]


def test_readonly_check_and_execute_do_not_write(ap):
    ap.fb.add("ad1", "as1", spend=1, adset_status="PAUSED")
    ap.tracker["ad1"] = {"conversions": 2}
    view = run(autopilot.collect())[0]
    db.set_setting("write_enabled", "0")
    assert run(autopilot.check(send=False))["acted"] == []
    result = run(autopilot.execute({"account": ACC, "adset_id": "as1", "action": "start_adset"}, view))
    assert not result["ok"]
    assert not writes(ap.fb)
    assert not db.q("SELECT id FROM fb_proposals WHERE status='failed'")


@pytest.mark.parametrize("entry", ["midnight", "deletions", "copies", "review", "copy_now"])
def test_readonly_scheduled_and_manual_entries_preserve_work(ap, entry):
    ap.fb.add("ad1", "as1", spend=3, adset_status="PAUSED")
    ap.tracker["ad1"] = {"conversions": 3}
    autopilot.set_duplication(CAMP, True, 2, OWNER["id"])
    run(autopilot.collect())
    db.exe("UPDATE fb_adsets SET stage=?,delete_approved_at='2026-10-21T01:00:00' WHERE adset_id='as1'", (R.TO_DELETE,))
    db.set_setting("write_enabled", "0")
    run(getattr(autopilot, entry)())
    assert not writes(ap.fb)
    assert db.one("SELECT stage, delete_approved_at FROM fb_adsets WHERE adset_id='as1'") == {
        "stage": R.TO_DELETE, "delete_approved_at": "2026-10-21T01:00:00"}


def test_readonly_tick_does_not_consume_daily_jobs(ap):
    db.set_setting("fb_autopilot", "1")
    db.set_setting("write_enabled", "0")
    run(autopilot.tick(autopilot._now_msk().replace(hour=14, minute=0)))
    assert not db.get_setting("fb_job_copies_day")


def test_readonly_yes_keeps_proposal_pending(asking):
    asking.fb.add("ad1", "as1", spend=1)
    pid = run(autopilot.check(send=False))["proposals"][0]
    db.set_setting("write_enabled", "0")
    with pytest.raises(autopilot.AutopilotError, match="Только чтение"):
        run(autopilot.answer(pid, "yes", OWNER["id"]))
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (pid,))["status"] == "pending"
    assert not writes(asking.fb)


def test_copy_pause_failure_keeps_recovery_ids_and_never_starts_ads(ap, monkeypatch):
    ap.fb.add("ad1", "as1", spend=3)
    ap.tracker["ad1"] = {"conversions": 3, "sales": 1, "sale_revenue": 20}
    view = run(autopilot.collect())[0]

    async def live(*_):
        copied = any(c[0] == "copy" for c in ap.fb.calls)
        if copied and 'newad' not in ap.fb.ads:
            # Supply the authoritative campaign/cabinet relationship required before touching new objects.
            ap.fb.add('newad','newcopy',ad_status='PAUSED')
        return {"adsets": {"as1": {"status": "ACTIVE"}, **({"newcopy": {"status": "ACTIVE"}} if copied else {})},
                "ads": {"ad1": {"status": "ACTIVE"}, **({"newad": {"status": "PAUSED"}} if copied else {})}}

    async def status(account, ids, action, **_):
        ap.fb.calls.append(("status", account, tuple(ids), action))
        return {"ok": True}

    monkeypatch.setattr(bridge, "live", live)
    monkeypatch.setattr(bridge, "set_status", status)
    ids, error = run(autopilot._copy_one(view, 1, "2099-01-02T00:00:00", "qa", False))
    assert ids == [] and error
    assert not [c for c in writes(ap.fb) if c[0] == "status" and c[-1] == "start"]
    saved = db.one("SELECT * FROM fb_adsets WHERE adset_id='newcopy'")
    assert saved and not saved["launch_at"] and saved["stage"] == R.COPY_SETUP_FAILED
    assert R.decide(R.AdsetView(adset_id="newcopy", stage=saved["stage"], status="PAUSED", leads=2)) is None
    assert not R.midnight_restarts([R.AdsetView(adset_id="newcopy", stage=saved["stage"], status="PAUSED")])["start"]


def test_copy_cap_clamps_request_to_remaining_allowance(ap):
    ap.fb.add("ad1", "as1", spend=3)
    ap.tracker["ad1"] = {"conversions": 3}
    autopilot.set_duplication(CAMP, True, 2, OWNER["id"])
    run(autopilot.collect())
    db.exe("UPDATE fb_adsets SET test_copies=9 WHERE adset_id='as1'")
    result = run(autopilot.copies())
    assert result["copies"] == 1
    assert db.one("SELECT test_copies FROM fb_adsets WHERE adset_id='as1'")["test_copies"] == 10


def test_copy_cap_shared_by_all_sources_in_bundle(ap):
    ap.fb.add("ad1", "as1", spend=3)
    ap.fb.add("ad2", "as2", spend=3)
    ap.tracker.update({"ad1": {"conversions": 3}, "ad2": {"conversions": 3}})
    autopilot.set_duplication(CAMP, True, 2, OWNER["id"])
    run(autopilot.collect())
    db.exe("UPDATE fb_adsets SET test_copies=9 WHERE adset_id='as1'")
    db.exe("UPDATE fb_adsets SET bundle='as1',is_copy=1 WHERE adset_id='as2'")
    result = run(autopilot.copies())
    assert result["copies"] == 1
    assert sum(c[3] for c in writes(ap.fb) if c[0] == "copy") == 1


def test_unchanged_failed_actions_back_off_and_escalate_then_reset(ap, monkeypatch):
    ap.fb.add("ad1", "as1", spend=1, adset_status="PAUSED")
    ap.tracker["ad1"] = {"conversions": 2}
    ap.fb.ignore_writes = True
    now = autopilot._now_msk()
    clock = [now]
    monkeypatch.setattr(autopilot, "_now_msk", lambda: clock[0])
    for minutes in [0, 0, 15, 45, 1440, 2880]:
        clock[0] = now + timedelta(minutes=minutes)
        run(autopilot.check(send=False))
    assert len(writes(ap.fb)) == 3
    overview = autopilot.overview()
    issue = next(i for i in overview["issues"] if i["action"] == "start_adset")
    assert issue["attempts"] == 3 and issue["manual_required"] and issue["last_error"]
    last = db.one("SELECT text FROM fb_proposals WHERE status='failed' ORDER BY rowid DESC LIMIT 1")
    assert "повторы остановлены" in last["text"] and "ручная проверка" in last["text"]
    assert overview["check_every_min"] == autopilot._check_every()
    ap.tracker["ad1"]["conversions"] = 3
    run(autopilot.check(send=False))
    assert len(writes(ap.fb)) == 4


def test_readonly_between_queued_uploads_leaves_unsent_job_resumable(fb, monkeypatch):
    original = bridge.launch

    async def launch(spec):
        result = await original(spec)
        db.set_setting("write_enabled", "0")
        return result

    monkeypatch.setattr(bridge, "launch", launch)
    batch = run_batch([job(AD1, "first.mp4"), job(AD1, "second.mp4")])
    assert len(fb.launched) == 1
    assert batch["jobs"][1]["status"] == "queued"
    assert batch["status"] in ("running", "waiting")


def test_failed_upload_is_terminal_and_never_adopts_manual_campaign(fb, monkeypatch):
    fb.fail_creative = "bad.mp4"
    batch = run_batch([job(AD1, "bad.mp4")])
    assert batch["status"] == "failed"
    assert not db.one("SELECT id FROM fb_launches WHERE resolved_at IS NULL")
    fb.campaigns[AD1]["manual"] = {"name": "Another buyer"}
    now = autopilot._now_msk()
    monkeypatch.setattr(autopilot, "_now_msk", lambda: now + timedelta(minutes=31))
    assert run(autopilot.resolve_launches()) == []
    assert autopilot.managed_campaigns() == []


def test_launch_marker_is_stable_and_fits_expanded_url_budget():
    spec = {"url_tags": "ad={{ad.id}}&pxl=123&external_id={{adset.id}}&x=" + "z" * 160}
    marked = launches.correlated_spec(spec)
    assert "ktl=" in marked["url_tags"]
    assert marked["url_tags"].startswith("ad={{ad.id}}&pxl=123&")
    assert launcher._expanded_size(marked["url_tags"]) <= launcher.URL_TAGS_BUDGET
    assert launches.correlated_spec(marked) == marked
    assert "ktl=" not in spec["url_tags"]


def test_successful_upload_never_adopts_unmarked_manual_campaign(fb, monkeypatch):
    async def manual_stats(*_, **__):
        return {"rows": [{"campaign_id": "manual", "ad_account_id": AD1, "url_tags": "ad=manual"}]}

    monkeypatch.setattr(bridge, "stats", manual_stats)
    batch = run_batch([job(AD1, "first.mp4")])
    assert not autopilot.managed_campaigns()
    assert batch["jobs"][0].get("verification_reason") or batch["jobs"][0].get("note")
    assert not db.one("SELECT id FROM fb_launches WHERE resolved_at IS NOT NULL")


def test_ambiguous_matching_launches_are_left_unmanaged(fb, monkeypatch):
    original_live = bridge.live

    async def ambiguous_live(*args, **kwargs):
        # Both matching campaigns must exist in the same live snapshot being correlated.
        if any(upload.get("cid") for upload in fb.uploads.values()):
            fb.campaigns[AD1]["manual"] = {"name": "duplicate marker"}
        return await original_live(*args, **kwargs)

    async def ambiguous_stats(*_, **__):
        tags = fb.launched[0]["url_tags"]
        return {"rows": [{"campaign_id": cid, "ad_account_id": AD1, "url_tags": tags}
                         for cid in fb.campaigns[AD1] if cid != "111"]}

    monkeypatch.setattr(bridge, "live", ambiguous_live)
    monkeypatch.setattr(bridge, "stats", ambiguous_stats)
    run_batch([job(AD1, "first.mp4")])
    assert not autopilot.managed_campaigns()


def test_scheduled_failures_back_off_and_stop_after_three_attempts(ap, monkeypatch):
    ap.fb.add("ad1", "as1", spend=1, adset_status="PAUSED")
    clock = [autopilot._now_msk()]
    monkeypatch.setattr(autopilot, "_now_msk", lambda: clock[0])

    async def failed(account, ids, action, **_):
        ap.fb.calls.append(("status", account, tuple(ids), action))
        raise bridge.BridgeError("unchanged vendor error")

    monkeypatch.setattr(bridge, "set_status", failed)
    start = clock[0]
    for minutes in [0, 0, 15, 45, 1440]:
        clock[0] = start + timedelta(minutes=minutes)
        run(autopilot.midnight())
    assert len(writes(ap.fb)) == 3
    issue = next(i for i in autopilot.overview()["issues"] if i["adset_id"] == "as1")
    assert issue["manual_required"] and issue["attempts"] == 3


def test_readonly_rechecked_between_scheduled_writes(ap, monkeypatch):
    ap.fb.add("ad1", "as1", spend=1, adset_status="PAUSED")
    ap.fb.add("ad2", "as2", spend=1, adset_status="PAUSED")
    original = bridge.set_status

    async def toggle(account, ids, action, **kw):
        result = await original(account, ids, action, **kw)
        db.set_setting("write_enabled", "0")
        return result

    monkeypatch.setattr(bridge, "set_status", toggle)
    with pytest.raises(Exception, match="Только чтение"):
        run(autopilot.midnight())
    assert len(writes(ap.fb)) == 1


def test_readonly_rechecked_after_launch_preflight(fb, monkeypatch):
    original = bridge.live

    async def toggle(*args):
        result = await original(*args)
        db.set_setting("write_enabled", "0")
        return result

    monkeypatch.setattr(bridge, "live", toggle)
    batch = run_batch([job(AD1, "first.mp4")])
    assert not fb.launched
    assert batch["jobs"][0]["status"] == "queued"


def test_overview_reports_actual_accelerated_interval(ap):
    db.set_setting("fb_check_every_min", "30")
    db.set_setting("fb_check_soon", "1")
    overview = autopilot.overview()
    assert overview["check_every_min"] == 10 and overview["nominal_check_every_min"] == 30
    assert overview["check_soon"]
    db.set_setting("fb_check_soon", "0")
    assert autopilot.overview()["check_every_min"] == 30


def test_paused_launch_batch_prevents_a_duplicate_batch(fb):
    db.exe("INSERT INTO fb_batches(id,account,keitaro_campaign_id,jobs,status,created_at) VALUES (?,?,?,?,?,?)",
           ("waiting", ACC, 125, db.jdump([{"status": "queued"}]), "running", "2026-10-21T10:00:00"))
    assert launches.running_for(ACC)["id"] == "waiting"


def test_scheduled_copy_start_requires_live_success_and_keeps_dry_run_schedule(ap):
    ap.fb.add("ad1", "copy1", adset_status="PAUSED")
    run(autopilot.collect())
    due = autopilot._iso(autopilot._now_msk() - timedelta(hours=1))
    db.exe("UPDATE fb_adsets SET is_copy=1, launch_at=? WHERE adset_id='copy1'", (due,))
    ap.fb.dry_run = True
    run(autopilot._start_scheduled_copies())
    assert db.one("SELECT launch_at FROM fb_adsets WHERE adset_id='copy1'")["launch_at"] == due
    ap.fb.dry_run = False
    ap.fb.ignore_writes = True
    assert run(autopilot._start_scheduled_copies()) == []
    assert db.one("SELECT launch_at FROM fb_adsets WHERE adset_id='copy1'")["launch_at"] == due


def test_midnight_never_reports_accepted_but_unchanged_as_started(ap):
    ap.fb.add("ad1", "as1", adset_status="PAUSED")
    ap.fb.ignore_writes = True
    result = run(autopilot.midnight())
    assert result["started"] == 0 and result["failed"] == 1


def buyer_cabinet():
    access.touch_user(BUYER)
    access.set_role(BUYER["id"], "buyer", [5], OWNER["id"])
    db.exe("UPDATE fb_cabinets SET user_id=? WHERE account=? AND ad_account=?", (BUYER["id"], ACC, AD1))


@pytest.mark.parametrize("revocation", ["cabinet", "role", "group"])
def test_queued_upload_rechecks_permission_before_next_creative(fb, monkeypatch, revocation):
    buyer_cabinet()
    original = bridge.launch
    campaign = {"id": 125, "group_id": 5}

    async def current_campaign(_):
        return dict(campaign)

    async def revoke_after_first(spec):
        result = await original(spec)
        if revocation == "cabinet":
            db.exe("UPDATE fb_cabinets SET user_id=? WHERE account=? AND ad_account=?", (OWNER["id"], ACC, AD1))
        elif revocation == "role":
            access.set_role(BUYER["id"], "viewer", [5], OWNER["id"])
        else:
            campaign["group_id"] = 4
        return result

    monkeypatch.setattr(keitaro, "campaign", current_campaign)
    monkeypatch.setattr(bridge, "launch", revoke_after_first)
    batch = run_batch([job(AD1, "first.mp4"), job(AD1, "second.mp4")], BUYER["id"])
    assert len(fb.launched) == 1
    assert batch["jobs"][1]["status"] in ("failed", "interrupted")
    assert batch["jobs"][1]["error"]
    assert batch["status"] == "partial"


@pytest.mark.parametrize("revocation", ["cabinet", "role"])
def test_permission_is_refreshed_after_tracking_campaign_await(fb, monkeypatch, revocation):
    buyer_cabinet()

    async def revoke_while_checking(_):
        if revocation == "cabinet":
            db.exe("UPDATE fb_cabinets SET user_id=? WHERE account=? AND ad_account=?", (OWNER["id"], ACC, AD1))
        else:
            access.set_role(BUYER["id"], "viewer", [5], OWNER["id"])
        return {"id": 125, "group_id": 5}

    monkeypatch.setattr(keitaro, "campaign", revoke_while_checking)
    batch = run_batch([job(AD1, "first.mp4")], BUYER["id"])
    assert not fb.launched
    assert batch["jobs"][0]["error"]


def test_lost_cabinet_does_not_cancel_other_authorized_jobs(fb):
    db.exe("DELETE FROM fb_cabinets WHERE account=? AND ad_account=?", (ACC, AD1))
    batch = run_batch([job(AD1, "foreign.mp4"), job(AD2, "authorized.mp4")])
    assert [s["creatives"] for s in fb.launched] == [["/data/media/authorized.mp4"]]
    assert batch["status"] == "partial"


def pause_parent(ap):
    ap.fb.add("ad1", "as1", spend=1, adset_status="CAMPAIGN_PAUSED")
    ap.tracker["ad1"] = {"conversions": 2, "sales": 1, "sale_revenue": 20}
    ap.fb.live_override[CAMP] = "PAUSED"
    run(autopilot.collect())
    db.exe("UPDATE fb_adsets SET stage=? WHERE adset_id='as1'", (R.HOOKED,))


def test_paused_parent_never_generates_failed_child_restart_attempts(ap):
    pause_parent(ap)
    for _ in range(4):
        assert not run(autopilot.check(send=False))["acted"]
    assert not writes(ap.fb)
    assert not db.q("SELECT id FROM fb_proposals WHERE status='failed'")
    view = run(autopilot.collect())[0]
    assert view.campaign_status == "PAUSED" and view.parent_blocked
    overview = autopilot.overview()
    row = next(s for s in overview["adsets"] if s["adset_id"] == "as1")
    assert row["blocked_reason"] and row["campaign_status"] == "PAUSED"
    issue = next(i for i in overview["issues"] if i["action"] == "parent_campaign_paused")
    assert issue["attempts"] == 0 and issue["manual_required"]
    assert ap.fb.live_override[CAMP] == "PAUSED"


@pytest.mark.parametrize("entry", ["midnight", "copies", "copy_now", "deletions"])
def test_parent_pause_preserves_children_in_scheduled_and_manual_jobs(ap, entry):
    pause_parent(ap)
    autopilot.set_duplication(CAMP, True, 2, OWNER["id"])
    if entry == "deletions":
        db.exe("UPDATE fb_adsets SET stage=?,delete_approved_at=? WHERE adset_id='as1'",
               (R.TO_DELETE, autopilot._iso(autopilot._now_msk())))
        ap.tracker["ad1"] = {"conversions": 0}
    run(getattr(autopilot, entry)())
    assert not writes(ap.fb)
    if entry == "deletions":
        assert db.one("SELECT stage FROM fb_adsets WHERE adset_id='as1'")["stage"] == R.TO_DELETE


def test_effective_campaign_paused_blocks_without_parent_row(ap):
    ap.fb.add("ad1", "as1", spend=1, adset_status="CAMPAIGN_PAUSED")
    ap.tracker["ad1"] = {"conversions": 2}
    assert not run(autopilot.check(send=False))["acted"]
    assert not writes(ap.fb)


def test_direct_start_is_blocked_when_parent_pauses_after_collection(ap):
    ap.fb.add("ad1", "as1", spend=1, adset_status="PAUSED")
    ap.tracker["ad1"] = {"conversions": 2}
    view = run(autopilot.collect())[0]
    ap.fb.live_override[CAMP] = "PAUSED"
    result = run(autopilot.execute({"account": ACC, "campaign_id": CAMP, "adset_id": "as1",
                                    "action": "start_adset"}, view))
    assert not result["ok"] and result["blocked"]
    assert not writes(ap.fb)


def test_scheduled_copy_stays_queued_under_paused_parent(ap):
    pause_parent(ap)
    due = autopilot._iso(autopilot._now_msk() - timedelta(hours=1))
    db.exe("UPDATE fb_adsets SET is_copy=1,launch_at=? WHERE adset_id='as1'", (due,))
    assert run(autopilot._start_scheduled_copies()) == []
    assert not writes(ap.fb)
    assert db.one("SELECT launch_at FROM fb_adsets WHERE adset_id='as1'")["launch_at"] == due


def test_copy_does_not_enable_new_ads_if_parent_pauses_during_creation(ap, monkeypatch):
    ap.fb.add("ad1", "as1", spend=1)
    ap.tracker["ad1"] = {"conversions": 2, "sales": 1, "sale_revenue": 20}
    view = run(autopilot.collect())[0]
    original = bridge.copy_adset

    async def copy_and_pause(*args, **kwargs):
        result = await original(*args, **kwargs)
        ap.fb.live_override[CAMP] = "PAUSED"
        for ad_id in list(ap.fb.ads):
            if ad_id != "ad1":
                ap.fb.ads[ad_id]["status"] = "PAUSED"
        return result

    monkeypatch.setattr(bridge, "copy_adset", copy_and_pause)
    ids, note = run(autopilot._copy_one(view, 1, "2099-01-01T00:00:00", "qa", False))
    assert ids == [] and note
    assert not [c for c in writes(ap.fb) if c[0] == "status" and c[-1] == "start"]
    assert db.one("SELECT adset_id FROM fb_adsets WHERE stage=? AND launch_at IS NULL", (R.COPY_SETUP_FAILED,))


def test_parent_resumed_by_person_allows_normal_child_rules_again(ap):
    pause_parent(ap)
    assert not run(autopilot.check(send=False))["acted"]
    ap.fb.live_override[CAMP] = "ACTIVE"
    ap.fb.ads["ad1"]["adset_status"] = "PAUSED"
    # The statistics' old effective status must not override the fresh console.
    assert ap.fb.ads["ad1"]["adset_effective_status"] == "CAMPAIGN_PAUSED"
    assert len(run(autopilot.check(send=False))["acted"]) == 1
    assert writes(ap.fb) == [("status", ACC, ("as1",), "start")]
    assert not [i for i in autopilot.overview()["issues"] if i["action"] == "parent_campaign_paused"]


def test_direct_ad_enable_respects_paused_parent_even_when_child_looks_active(ap):
    ap.fb.add("ad1", "as1", spend=1, ad_status="PAUSED")
    view = run(autopilot.collect())[0]
    ap.fb.live_override[CAMP] = "PAUSED"
    result = run(autopilot.execute({"account": ACC, "campaign_id": CAMP, "adset_id": "as1", "ad_id": "ad1",
                                    "action": "start_ad"}, view))
    assert not result["ok"] and result["blocked"]
    assert not writes(ap.fb)
