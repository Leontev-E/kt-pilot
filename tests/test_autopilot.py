"""The autopilot end to end against a fake bridge and a fake tracker: check, propose, answer, the daily jobs."""
import asyncio
from datetime import datetime, timedelta

import pytest

from app import access, autopilot, bridge, db, keitaro
from app import rules as R
from tests.conftest import OWNER

ACC, AD, CAMP = "19046776", "1453011756649103", "120254687106800066"
# the rules as they were before the owner's changes of 2026-10-16, so these tests keep reading the asked deletion and
# the hand-switched duplication; the new defaults have tests of their own
BEFORE_16 = {"auto_delete_no_leads": False, "auto_duplication": False}


class FakeBridge:
    """Facebook as FBTool shows it: rows per ad, with the ad set and campaign around it."""

    def __init__(self):
        self.ads = {}          # ad_id -> row
        self.calls = []
        self.dry_run = False
        self.ignore_writes = False     # FBTool answers 200 but Facebook does not change
        self.live_override = {}        # id -> status Facebook really has while the statistics still lag
        self.live_missing = False      # the console came back without its table
        self.slow = False              # let other coroutines run while «Facebook» answers
        self.deleted = set()           # gone from the console; the statistics keep listing them for a while

    def add(self, ad_id, adset_id, spend=0.0, leads_fb=0, adset_status="ACTIVE", ad_status="ACTIVE",
            campaign_id=CAMP, name="UZ // DemoOffer - 1"):
        self.ads[ad_id] = {"id": ad_id, "account": ACC, "ad_account_id": AD, "name": "UZ // DemoOffer",
                           "status": ad_status, "effective_status": ad_status, "campaign_id": campaign_id,
                           "campaign_name": "UZ // DemoOffer", "adset_id": adset_id, "adset_name": name,
                           "adset_status": adset_status, "adset_effective_status": adset_status,
                           "adset_daily_budget": 15.0, "spend": spend, "leads": leads_fb, "impressions": 100,
                           "clicks": 5}

    async def stats(self, account, dates="", ad_account="all", level="ad"):
        self.calls.append(("stats", account, dates))
        if self.slow:                  # a real yield to the loop (asyncio.sleep is patched out in these tests)
            loop = asyncio.get_running_loop()
            fut = loop.create_future()
            loop.call_soon(fut.set_result, None)
            await fut
        return {"rows": list(self.ads.values())}

    async def live(self, account, ad_account):
        out = {"adsets": {}, "ads": {}, "campaigns": {}}
        if self.live_missing:
            return out
        for r in self.ads.values():
            if r["campaign_id"] not in self.deleted:      # a campaign stays even with every ad set deleted
                out["campaigns"][r["campaign_id"]] = {"status": self.live_override.get(r["campaign_id"], "ACTIVE")}
            if {r["id"], r["adset_id"], r["campaign_id"]} & self.deleted:
                continue
            st = self.live_override.get(r["adset_id"], r["adset_status"])
            out["adsets"][r["adset_id"]] = {"status": st}
            ad = self.live_override.get(r["id"], r["status"])
            out["ads"][r["id"]] = {"status": "ADSET_PAUSED" if st == "PAUSED" and ad == "ACTIVE" else ad}
        return out

    async def set_status(self, account, ids, action, caller=""):
        self.calls.append(("status", account, tuple(ids), action))
        if not self.dry_run and not self.ignore_writes:
            for r in self.ads.values():
                for i in ids:
                    if r["id"] == i:
                        r["status"] = "ACTIVE" if action == "start" else "PAUSED"
                    if r["adset_id"] == i:
                        r["adset_status"] = "ACTIVE" if action == "start" else "PAUSED"
        return {"ok": True, "dry_run": self.dry_run}

    async def delete_objects(self, account, ids, caller=""):
        self.calls.append(("delete", account, tuple(ids)))
        if not self.dry_run and not self.ignore_writes:
            self.deleted |= set(ids)
        return {"ok": True, "dry_run": self.dry_run}

    async def copy_adset(self, account, adset_id, count=1, caller=""):
        self.calls.append(("copy", account, adset_id, count))
        if not self.dry_run:
            for n in range(count):
                self.add(f"copyad{len(self.ads)}", f"copyset{len(self.ads)}", name="UZ // DemoOffer - 1 - Copy")
        return {"ok": True, "dry_run": self.dry_run}


@pytest.fixture
def ap(env, monkeypatch):
    access.touch_user(OWNER)
    fb = FakeBridge()
    tracker = {}

    async def fake_report(dims, f, t, filters, measures=None, sort=None, limit=1000, ttl=120, strict=False, **kw):
        rows = [{"clicks": 0, "conversions": 0, "sales": 0, "rejected": 0, "sale_revenue": 0.0,
                 "sub_id_6": k, **v} for k, v in tracker.items()]
        return {"rows": rows, "total": len(rows)}

    linked = {"convs": [], "clicks": []}      # the domonetka campaign 126 and the visitors' clicks in 125

    async def fake_campaign(cid):
        return {"id": cid, "alias": "main", "parameters": {
            "sub_id_6": {"name": "ad", "placeholder": "{{ad.id}}"},
            "sub_id_10": {"name": "domonetka", "placeholder": "https://tracker.example.test/dom1"}}}

    async def fake_campaign_map():
        out = {125: {"id": 125, "alias": "main"}, 126: {"id": 126, "alias": "dom1"}}
        for r in db.q("SELECT DISTINCT keitaro_campaign_id FROM fb_campaigns WHERE keitaro_campaign_id IS NOT NULL"):
            kid = int(r["keitaro_campaign_id"])
            out.setdefault(kid, {"id": kid, "alias": f"c{kid}"})
        return out

    async def fake_call(method, path, body=None, **kw):
        if path == "/conversions/log":
            rows = [{"postback_datetime": "2026-10-07 00:00:00", "revenue": 0.0, **c} for c in linked["convs"]]
            return {"rows": rows, "total": len(rows)}
        if path == "/clicks/log":
            codes = next(f["expression"] for f in body["filters"] if f["name"] == "visitor_code")
            rows = [{"datetime": "2026-10-07 00:00:00", **c}
                    for c in linked["clicks"] if c["visitor_code"] in codes]
            return {"rows": rows, "total": len(rows)}
        return {}

    for name in ("stats", "live", "set_status", "delete_objects", "copy_adset"):
        monkeypatch.setattr(bridge, name, getattr(fb, name))
    monkeypatch.setattr(bridge, "enabled", lambda: True)
    monkeypatch.setattr(keitaro, "report", fake_report)
    monkeypatch.setattr(keitaro, "campaign", fake_campaign)
    monkeypatch.setattr(keitaro, "campaign_map", fake_campaign_map)
    monkeypatch.setattr(keitaro, "call", fake_call)
    keitaro.invalidate("ap:linked:")
    monkeypatch.setattr(autopilot.asyncio, "sleep", _no_sleep)
    autopilot.manage(CAMP, ACC, AD, "UZ // DemoOffer", 125, OWNER["id"])
    # a message per action, as before 2026-10-10, so these tests read each report; the digest has its own tests
    db.set_setting("fb_notify_mode", "each")
    db.set_setting("fb_rules", db.jdump(BEFORE_16))

    class A:
        pass
    a = A()
    a.fb, a.tracker, a.env, a.linked = fb, tracker, env, linked
    return a


@pytest.fixture
def asking(ap):
    """Stops switched back to waiting for «Да», as they were before the owner made them automatic."""
    db.set_setting("fb_rules", db.jdump({**BEFORE_16, "auto_actions": []}))
    return ap


async def _no_sleep(*_):
    return None


def run(c):
    return asyncio.run(c)


def sent_texts(env):
    return [c.get("text", "") for c in env.tg.calls if c.get("method") in ("sendMessage", "editMessageText")]


# ---------------------------------------------------------------- what is ours

def test_only_handed_over_campaigns_are_looked_at(ap):
    ap.fb.add("ad1", "as1", spend=0.2)
    ap.fb.add("other", "foreign", spend=50.0, campaign_id="someone-elses")
    views = run(autopilot.collect())
    assert [v.adset_id for v in views] == ["as1"]


def test_tracker_figures_are_matched_even_when_facebook_cut_the_ad_id(ap):
    ap.fb.add("120254687109960066", "as1", spend=3.0)
    ap.tracker["120254687109960"] = {"clicks": 11, "conversions": 2, "sales": 1, "sale_revenue": 12.0}
    v = run(autopilot.collect())[0]
    assert v.leads == 2 and v.sales == 1 and v.revenue == 12.0


def test_domonetka_leads_count_for_the_ad_the_visitor_came_from(ap):
    """Seen live: FB 5 leads, campaign 125 had 2, the other 3 were in its domonetka with an empty `ad`.
    Without them CPL read $1.54 and the only adset with leads was about to be stopped."""
    ap.fb.add("120254687107850066", "as1", spend=3.07)
    ap.tracker["120254687107850066"] = {"clicks": 51, "conversions": 2, "sales": 0, "sale_revenue": 0.0}
    ap.linked["convs"] = [{"visitor_code": "v1", "status": "lead", "sub_id_6": ""},
                          {"visitor_code": "v2", "status": "lead", "sub_id_6": ""},
                          {"visitor_code": "v3", "status": "sale", "revenue": 18.0, "sub_id_6": ""},
                          {"visitor_code": "stranger", "status": "lead", "sub_id_6": ""}]
    ap.linked["clicks"] = [{"visitor_code": "v1", "sub_id_6": "120254687107850066"},
                           {"visitor_code": "v2", "sub_id_6": "120254687107850066"},
                           {"visitor_code": "v3", "sub_id_6": "120254687107850"}]   # cut short by Facebook
    v = run(autopilot.collect())[0]
    assert v.leads == 5 and v.sales == 1 and v.revenue == 18.0      # the stranger's lead is not ours
    assert v.cpl == round(3.07 / 5, 3)
    assert run(autopilot.check())["proposals"] == []                # $0.61 a lead: nothing to stop


# ---------------------------------------------------------------- п. 8, 9: the stop is done at once, then reported

def test_spend_without_leads_stops_the_adset_at_once_and_reports_it(ap):
    ap.fb.add("ad1", "as1", spend=0.75)
    res = run(autopilot.check())
    assert res["proposals"] == [] and len(res["acted"]) == 1
    assert ("status", ACC, ("as1",), "stop") in ap.fb.calls
    p = db.one("SELECT * FROM fb_proposals WHERE id=?", (res["acted"][0],))
    assert p["status"] == "done" and p["reply"] == "автоматически" and p["executed_at"]
    assert db.one("SELECT stage FROM fb_adsets WHERE adset_id='as1'")["stage"] == R.STOPPED
    sent = [c for c in ap.env.tg.calls if c.get("method") == "sendMessage"]
    assert len(sent) == 1 and "reply_markup" not in sent[0]                # a report, no buttons
    assert "автоматически, без подтверждения" in sent[0]["text"]
    assert "Результат: остановить адсет - выполнено" in sent[0]["text"] and "Расход Meta Ads: $0.75" in sent[0]["text"]
    j = db.q("SELECT * FROM fb_journal WHERE event='auto'")[-1]
    assert j["needs_confirmation"] == 0 and j["result"] == "ok" and j["spend"] == 0.75


def test_an_expensive_lead_stops_the_adset_too(ap):
    ap.fb.add("ad1", "as1", spend=4.0, leads_fb=2)
    ap.tracker["ad1"] = {"clicks": 60, "conversions": 2, "sales": 0, "sale_revenue": 0.0}
    res = run(autopilot.check())
    assert len(res["acted"]) == 1 and ("status", ACC, ("as1",), "stop") in ap.fb.calls
    assert db.one("SELECT rule FROM fb_proposals WHERE id=?", (res["acted"][0],))["rule"] == "9"


def test_a_stopped_adset_is_stopped_once(ap):
    ap.fb.add("ad1", "as1", spend=0.75)
    run(autopilot.check())
    again = run(autopilot.check())
    assert again["acted"] == [] and again["proposals"] == []
    assert len([c for c in ap.fb.calls if c[0] == "status"]) == 1


def test_a_stop_just_done_is_not_repeated_while_the_statistics_lag(ap, monkeypatch):
    ap.fb.add("ad1", "as1", spend=0.75)
    run(autopilot.check())
    ap.fb.ads["ad1"]["adset_status"] = "ACTIVE"
    ap.fb.live_override["as1"] = "ACTIVE"            # even the console still shows it running
    assert run(autopilot.check())["acted"] == []
    assert len([c for c in ap.fb.calls if c[0] == "status"]) == 1


def test_a_failed_automatic_stop_is_reported_and_tried_again(ap, monkeypatch):
    """An accepted command with unchanged live state retries after a cooldown."""
    ap.fb.add("ad1", "as1", spend=0.75)
    ap.fb.ignore_writes = True
    pid = run(autopilot.check())["acted"][0]
    p = db.one("SELECT * FROM fb_proposals WHERE id=?", (pid,))
    assert p["status"] == "failed" and "не изменился" in p["result"]
    assert db.one("SELECT stage FROM fb_adsets WHERE adset_id='as1'")["stage"] == R.NEW
    assert any("Попробую снова" in t for t in sent_texts(ap.env))
    assert db.q("SELECT * FROM fb_journal WHERE event='auto'")[-1]["result"] == "ошибка"
    assert run(autopilot.check())["acted"] == []
    later = autopilot._now_msk() + timedelta(minutes=15)
    monkeypatch.setattr(autopilot, "_now_msk", lambda: later)
    assert len(run(autopilot.check())["acted"]) == 1
    assert len([c for c in ap.fb.calls if c[0] == "status"]) == 2


def test_no_automatic_stop_on_a_status_the_console_did_not_confirm(ap):
    ap.fb.add("ad1", "as1", spend=0.75)
    ap.fb.live_missing = True
    assert run(autopilot.check())["acted"] == []
    assert not [c for c in ap.fb.calls if c[0] == "status"]


def test_an_automatic_stop_in_a_dry_run_does_not_pretend(ap):
    ap.fb.dry_run = True
    ap.fb.add("ad1", "as1", spend=0.75)
    run(autopilot.check())
    assert any("сухой режим" in t for t in sent_texts(ap.env))
    assert db.one("SELECT stage FROM fb_adsets WHERE adset_id='as1'")["stage"] == R.NEW


def test_a_stop_proposal_left_open_is_replaced_by_the_automatic_stop(ap):
    db.set_setting("fb_rules", db.jdump({**BEFORE_16, "auto_actions": []}))
    ap.fb.add("ad1", "as1", spend=0.75)
    old = run(autopilot.check())["proposals"][0]
    db.set_setting("fb_rules", db.jdump(BEFORE_16))
    assert len(run(autopilot.check())["acted"]) == 1
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (old,))["status"] == "expired"
    assert any("Больше не нужно отвечать" in t for t in sent_texts(ap.env))
    with pytest.raises(autopilot.AutopilotError):
        run(autopilot.answer(old, "yes", OWNER["id"]))
    assert len([c for c in ap.fb.calls if c[0] == "status"]) == 1


def test_an_automatic_stop_cut_by_a_restart_is_closed(ap):
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["acted"][0]
    old = (autopilot._now_msk() - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%S")
    db.exe("UPDATE fb_proposals SET status='executing', decided_at=? WHERE id=?", (old, pid))
    autopilot.expire_old()
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (pid,))["status"] == "failed"


def _interrupted(ap, status: str) -> str:
    """An automatic stop sent to FBTool just before a restart: recorded «executing», never finished."""
    ap.fb.add("ad1", "as1", spend=0.75)
    db.set_setting("fb_rules", db.jdump({**BEFORE_16, "auto_actions": []}))
    run(autopilot.check(send=False))                        # the ad set is known; no action yet
    db.set_setting("fb_rules", db.jdump(BEFORE_16))
    db.exe("DELETE FROM fb_proposals")
    ap.fb.ads["ad1"]["adset_status"] = status
    ap.fb.live_override["as1"] = status
    old = (autopilot._now_msk() - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S")
    db.exe("""INSERT INTO fb_proposals(id, adset_id, ad_id, campaign_id, account, action, rule, reason, text, fingerprint,
              stage, stats, status, created_at, decided_at, reply) VALUES ('cut1','as1','ad1',?,?,'stop_adset','8',
              'Расход достиг $0.75. В Keitaro лидов нет','', 'fp', ?, ?, 'executing', ?, ?, 'автоматически')""",
           (db.one("SELECT campaign_id FROM fb_adsets WHERE adset_id='as1'")["campaign_id"], ACC, R.STOPPED,
            db.jdump({"spend": 0.75, "leads": 0, "status": "ACTIVE", "ad_status": "ACTIVE"}), old, old))
    return "cut1"


def test_an_automatic_stop_done_before_a_restart_is_finished_and_reported(ap):
    """2026-10-09 14:49: the stop reached Facebook, the restart came before the report."""
    pid = _interrupted(ap, "PAUSED")
    calls = len([c for c in ap.fb.calls if c[0] == "status"])
    res = run(autopilot.check())
    p = db.one("SELECT * FROM fb_proposals WHERE id=?", (pid,))
    assert p["status"] == "done" and "после перезапуска" in p["result"]
    assert db.one("SELECT stage FROM fb_adsets WHERE adset_id='as1'")["stage"] == R.STOPPED
    assert res["acted"] == [] and len([c for c in ap.fb.calls if c[0] == "status"]) == calls
    assert any("Статус до действия: ACTIVE" in t and "после перезапуска" in t for t in sent_texts(ap.env))
    assert db.q("SELECT * FROM fb_journal WHERE event='auto'")[-1]["result"] == "ok"


def test_an_automatic_stop_cut_before_facebook_did_it_is_done_again(ap):
    pid = _interrupted(ap, "ACTIVE")
    res = run(autopilot.check())
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (pid,))["status"] == "failed"
    assert len(res["acted"]) == 1 and ("status", ACC, ("as1",), "stop") in ap.fb.calls


# ---------------------------------------------------------------- п. 5: proposals and the four answers
# The stop of п. 8 is the vehicle here, with stops switched back to asking; the same answers serve every
# action that still waits for a person.

@pytest.mark.usefixtures("asking")
def test_spend_without_leads_becomes_a_proposal_with_four_buttons(ap):
    ap.fb.add("ad1", "as1", spend=0.75)
    res = run(autopilot.check())
    assert len(res["proposals"]) == 1
    p = db.one("SELECT * FROM fb_proposals WHERE id=?", (res["proposals"][0],))
    assert p["action"] == "stop_adset" and p["rule"] == "8" and p["status"] == "pending"
    kb = autopilot.keyboard(p["id"])
    assert [b["text"] for row in kb for b in row] == ["✅ Да", "✖ Нет", "⏸ Подожди", "🔁 Проверь позже"]
    assert any("Предлагаемое действие: остановить адсет" in t for t in sent_texts(ap.env))
    assert ("status", ACC, ("as1",), "stop") not in ap.fb.calls      # nothing happens before «Да»


@pytest.mark.usefixtures("asking")
def test_the_same_proposal_is_not_sent_twice(ap):
    ap.fb.add("ad1", "as1", spend=0.75)
    run(autopilot.check())
    second = run(autopilot.check())
    assert second["proposals"] == [] and second["silenced"] == ["as1"]


@pytest.mark.usefixtures("asking")
def test_yes_stops_the_adset(ap):
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]
    line = run(autopilot.answer(pid, "yes", OWNER["id"]))
    assert "выполнено" in line
    assert ("status", ACC, ("as1",), "stop") in ap.fb.calls
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (pid,))["status"] == "done"
    j = db.q("SELECT * FROM fb_journal WHERE event='answer'")
    assert j and j[-1]["reply"] == "Да" and j[-1]["spend"] == 0.75


@pytest.mark.usefixtures("asking")
def test_a_lead_arriving_before_yes_cancels_the_stop(ap):
    """п. 3, 8: the proposal said «no leads», a lead came in while nobody answered - «Да» must not stop it now."""
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]
    ap.tracker["ad1"] = {"clicks": 20, "conversions": 1, "sales": 0, "sale_revenue": 0.0}
    line = run(autopilot.answer(pid, "yes", OWNER["id"]))
    assert "цифры изменились" in line
    assert not [c for c in ap.fb.calls if c[0] == "status"]
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (pid,))["status"] == "stale"
    assert db.q("SELECT * FROM fb_journal WHERE event='answer'")[-1]["executed"] == "не выполнено: цифры изменились"


@pytest.mark.usefixtures("asking")
def test_yes_waits_when_the_figures_cannot_be_rechecked(ap, monkeypatch):
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]

    async def down(*a, **kw):
        raise bridge.BridgeError("FBTool-мост недоступен")
    monkeypatch.setattr(bridge, "stats", down)
    with pytest.raises(autopilot.AutopilotError, match="ещё раз"):
        run(autopilot.answer(pid, "yes", OWNER["id"]))
    p = db.one("SELECT * FROM fb_proposals WHERE id=?", (pid,))
    assert p["status"] == "pending" and p["decided_by"] is None       # still answerable
    assert not [c for c in ap.fb.calls if c[0] == "status"]


def test_lagging_statistics_do_not_resurrect_a_stopped_adset(ap):
    """Seen live on 2026-10-07: paused at 16:50, the statistics still said ACTIVE at 17:05. The console wins."""
    ap.fb.add("ad1", "as1", spend=1.4)
    ap.fb.live_override["as1"] = "PAUSED"
    assert run(autopilot.check())["proposals"] == []
    s = db.one("SELECT * FROM fb_journal WHERE event='check' ORDER BY id DESC LIMIT 1")
    assert s["status"] == "PAUSED"


@pytest.mark.usefixtures("asking")
def test_yes_is_not_reported_done_unless_facebook_changed(ap):
    """FBTool answered 200 and did nothing: the person must hear that, not «выполнено»."""
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]
    ap.fb.ignore_writes = True
    line = run(autopilot.answer(pid, "yes", OWNER["id"]))
    assert "не изменился" in line
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (pid,))["status"] == "failed"
    assert db.one("SELECT stage FROM fb_adsets WHERE adset_id='as1'")["stage"] == R.NEW


@pytest.mark.usefixtures("asking")
def test_a_stop_just_carried_out_is_not_proposed_again(ap, monkeypatch):
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]
    run(autopilot.answer(pid, "yes", OWNER["id"]))
    ap.fb.ads["ad1"]["adset_status"] = "ACTIVE"      # the cache lags again, and the console is unreachable

    async def down(*a, **kw):
        raise bridge.BridgeError("консоль не открылась")
    monkeypatch.setattr(bridge, "live", down)
    assert run(autopilot.check())["proposals"] == []


@pytest.mark.usefixtures("asking")
def test_two_yes_presses_run_the_action_once(ap):
    """Seen live: the re-check takes half a minute and «Да» was pressed three times. One action, one verdict."""
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]
    ap.fb.slow = True

    async def both():
        return await asyncio.gather(autopilot.answer(pid, "yes", OWNER["id"]),
                                    autopilot.answer(pid, "yes", OWNER["id"]), return_exceptions=True)
    res = run(both())
    errors = [r for r in res if isinstance(r, Exception)]
    assert len(errors) == 1 and "Уже выполняю" in str(errors[0])
    assert len([c for c in ap.fb.calls if c[0] == "status"]) == 1
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (pid,))["status"] == "done"


@pytest.mark.usefixtures("asking")
def test_the_first_press_is_acknowledged_at_once(ap):
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]
    seen = []

    async def note(text):
        seen.append(text)
    run(autopilot.answer(pid, "yes", OWNER["id"], on_claimed=note))
    assert seen and "принято" in seen[0]


def test_no_proposal_on_a_status_the_console_did_not_confirm(ap):
    ap.fb.add("ad1", "as1", spend=0.75)
    ap.fb.live_missing = True
    assert run(autopilot.check())["proposals"] == []


@pytest.mark.usefixtures("asking")
def test_yes_needs_a_status_the_console_confirms(ap):
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]
    ap.fb.live_missing = True
    with pytest.raises(autopilot.AutopilotError, match="не подтвердила"):
        run(autopilot.answer(pid, "yes", OWNER["id"]))
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (pid,))["status"] == "pending"
    assert not [c for c in ap.fb.calls if c[0] == "status"]


@pytest.mark.usefixtures("asking")
def test_a_claim_left_by_a_restart_goes_back_to_waiting(ap):
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]
    old = (autopilot._now_msk() - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%S")
    db.exe("UPDATE fb_proposals SET status='answering', decided_at=? WHERE id=?", (old, pid))
    autopilot.expire_old()
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (pid,))["status"] == "pending"


@pytest.mark.usefixtures("asking")
def test_no_changes_nothing_and_stays_quiet(ap):
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]
    run(autopilot.answer(pid, "no", OWNER["id"]))
    assert not [c for c in ap.fb.calls if c[0] == "status"]
    assert run(autopilot.check())["proposals"] == []


@pytest.mark.usefixtures("asking")
def test_no_is_overridden_when_the_figures_move(ap):
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]
    run(autopilot.answer(pid, "no", OWNER["id"]))
    ap.fb.ads["ad1"]["spend"] = 2.0               # another dollar and more spent, still no lead
    assert len(run(autopilot.check())["proposals"]) == 1


@pytest.mark.usefixtures("asking")
def test_hold_keeps_the_status_and_silences_the_adset(ap):
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]
    line = run(autopilot.answer(pid, "hold", OWNER["id"]))
    assert "сохранён" in line
    assert db.one("SELECT hold_until FROM fb_adsets WHERE adset_id='as1'")["hold_until"]
    assert run(autopilot.check())["proposals"] == []


@pytest.mark.usefixtures("asking")
def test_later_schedules_a_recheck(ap):
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]
    line = run(autopilot.answer(pid, "later", OWNER["id"]))
    assert "перепроверю" in line
    p = db.one("SELECT * FROM fb_proposals WHERE id=?", (pid,))
    assert p["status"] == "later" and p["recheck_at"]


@pytest.mark.usefixtures("asking")
def test_unrelated_buyer_cannot_answer_another_campaign(ap):
    access.touch_user({"id": 5001, "first_name": "Тимур"})
    access.set_role(5001, "buyer", [4], OWNER["id"])
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]
    with pytest.raises(autopilot.AutopilotError, match="владелец кампании"):
        run(autopilot.answer(pid, "yes", 5001))


@pytest.mark.usefixtures("asking")
def test_a_dry_run_bridge_never_pretends(ap):
    ap.fb.dry_run = True
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]
    line = run(autopilot.answer(pid, "yes", OWNER["id"]))
    assert "сухой режим" in line
    assert db.one("SELECT stage FROM fb_adsets WHERE adset_id='as1'")["stage"] == R.NEW


# ---------------------------------------------------------------- п. 12 and the ad-level pause

def test_thirteen_leads_without_approve_pause_the_ad_and_wait(ap):
    """п. 12, automatic since 2026-10-10: the ad is paused at the ad level and the four-day wait begins."""
    ap.fb.add("ad1", "as1", spend=18.0, leads_fb=13)
    ap.tracker["ad1"] = {"clicks": 400, "conversions": 13, "sales": 0, "sale_revenue": 0.0}
    pid = run(autopilot.check())["acted"][0]
    p = db.one("SELECT * FROM fb_proposals WHERE id=?", (pid,))
    assert p["action"] == "stop_ad" and p["status"] == "done" and "Период ожидания: 4 полных дня" in p["text"]
    assert ("status", ACC, ("ad1",), "stop") in ap.fb.calls
    s = db.one("SELECT * FROM fb_adsets WHERE adset_id='as1'")
    assert s["stage"] == R.WAIT_APPROVE and s["ad_paused_at"]


# ---------------------------------------------------------------- п. 10: 00:00

def test_midnight_restarts_adset_pauses_but_not_paused_ads(ap):
    ap.fb.add("ad1", "as1", spend=0.8, adset_status="PAUSED")
    ap.fb.add("ad2", "as2", spend=18.0, adset_status="PAUSED", ad_status="PAUSED")
    run(autopilot.collect())
    db.exe("UPDATE fb_adsets SET stage=? WHERE adset_id='as2'", (R.WAIT_APPROVE,))
    res = run(autopilot.midnight())
    assert res["started"] == 1 and res["held"] == 1
    assert ("status", ACC, ("as1",), "start") in ap.fb.calls
    assert not any(c[0] == "status" and "as2" in c[2] for c in ap.fb.calls)
    assert any("00:00" in t for t in sent_texts(ap.env))


# ---------------------------------------------------------------- п. 11: 03:00

def test_a_stopped_adset_is_not_asked_about_deletion_in_the_half_hourly_check(ap):
    """п. 8: it stays a candidate and gets the rest of the day for a late lead."""
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    assert run(autopilot.check())["proposals"] == []


def test_approved_deletion_waits_for_three_am(ap):
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    pid = run(autopilot.review())["proposals"][0]
    assert db.one("SELECT action FROM fb_proposals WHERE id=?", (pid,))["action"] == "delete_adset"
    run(autopilot.answer(pid, "yes", OWNER["id"]))
    assert not [c for c in ap.fb.calls if c[0] == "delete"]       # not yet
    res = run(autopilot.deletions())
    assert res["deleted"] == 1 and ("delete", ACC, ("as1",)) in ap.fb.calls
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (pid,))["status"] == "done"


def test_accepted_but_unperformed_adset_deletion_stays_under_control(ap):
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    pid = run(autopilot.review())["proposals"][0]
    run(autopilot.answer(pid, "yes", OWNER["id"]))
    ap.fb.ignore_writes = True
    result = run(autopilot.deletions())
    state = db.one("SELECT * FROM fb_adsets WHERE adset_id='as1'")
    assert result["deleted"] == 0
    assert state["stage"] == R.TO_DELETE and state["deleted_at"] is None
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (pid,))["status"] == "approved"
    assert db.one("SELECT error FROM fb_journal WHERE event='deletion'")["error"]


def test_a_falsely_deleted_live_adset_is_checked_and_stopped_again(ap):
    ap.fb.add("ad1", "as1", spend=0.1)
    run(autopilot.check())
    db.exe("UPDATE fb_adsets SET stage=?, deleted_at=?, delete_approved_at=? WHERE adset_id='as1'",
           (R.DELETED, "2026-10-28T03:05:31", "2026-10-27T23:00:00"))
    ap.fb.ads["ad1"]["spend"] = 7.38
    ap.tracker["ad1"] = {"conversions": 3, "sales": 0, "sale_revenue": 0}
    result = run(autopilot.check())
    assert result["acted"]
    assert ("status", ACC, ("as1",), "stop") in ap.fb.calls
    state = db.one("SELECT * FROM fb_adsets WHERE adset_id='as1'")
    assert state["deleted_at"] is None and state["delete_approved_at"] is None
    assert state["stage"] == R.STOPPED
    assert db.one("SELECT id FROM fb_journal WHERE event='deletion_reconciled'")


def test_a_deleted_adset_is_not_restored_from_cached_statistics_alone(ap):
    ap.fb.add("ad1", "as1", spend=0.1)
    run(autopilot.check())
    db.exe("UPDATE fb_adsets SET stage=?, deleted_at='2026-10-28T03:00:00' WHERE adset_id='as1'", (R.DELETED,))
    ap.fb.live_missing = True
    assert run(autopilot.check())["adsets"] == 0
    assert db.one("SELECT stage FROM fb_adsets WHERE adset_id='as1'")["stage"] == R.DELETED


def test_deletion_is_not_confirmed_when_only_the_adset_table_is_missing(ap, monkeypatch):
    async def incomplete(*_):
        return {"adsets": {}, "ads": {"other_ad": {"status": "ACTIVE"}},
                "campaigns": {CAMP: {"status": "ACTIVE"}}}
    monkeypatch.setattr(bridge, "live", incomplete)
    assert not run(autopilot._adset_gone(ACC, AD, "as1", CAMP, ["ad1"], tries=1))


def test_overview_exposes_the_confirmed_ad_pause_inside_an_active_adset(ap):
    ap.fb.add("ad1", "as1", spend=12, ad_status="PAUSED")
    ap.tracker["ad1"] = {"conversions": 13, "sales": 0}
    run(autopilot.check())
    row = next(s for s in autopilot.overview()["adsets"] if s["adset_id"] == "as1")
    assert row["status"] == "ACTIVE" and row["ad_status"] == "PAUSED"


def test_midnight_does_not_submit_starts_for_objects_missing_from_the_live_console(ap):
    ap.fb.add("ad1", "as1", spend=0.1, adset_status="PAUSED")
    ap.fb.deleted.add("as1")
    ap.fb.deleted.add(CAMP)
    result = run(autopilot.midnight())
    assert result["started"] == result["failed"] == 0
    assert not [c for c in ap.fb.calls if c[0] == "status"]


def test_midnight_keeps_paused_an_adset_whose_deletion_is_unanswered(ap):
    """п. 11: without an answer it is not deleted and stays paused - the 00:00 restart must not undo that."""
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    run(autopilot.review())
    res = run(autopilot.midnight())
    assert res["started"] == 0 and res["held"] == 1
    assert not [c for c in ap.fb.calls if c[0] == "status"]


def test_a_late_lead_cancels_an_approved_deletion(ap):
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    pid = run(autopilot.review())["proposals"][0]
    run(autopilot.answer(pid, "yes", OWNER["id"]))
    ap.tracker["ad1"] = {"clicks": 30, "conversions": 1, "sales": 0, "sale_revenue": 0.0}
    res = run(autopilot.deletions())
    assert res == {"deleted": 0, "kept": 1, "campaigns": 0}
    assert not [c for c in ap.fb.calls if c[0] == "delete"]


def _aged(campaign_id=CAMP, hours=7, neighbour=None):
    if neighbour:                    # the cabinet is never bare: someone else's campaign runs next to ours
        neighbour.add("other_ad", "other_set", spend=1.0, campaign_id="120254600000000066")
    db.exe("UPDATE fb_campaigns SET created_at=? WHERE campaign_id=?",
           (autopilot._iso(autopilot._now_msk() - timedelta(hours=hours)), campaign_id))


def _approve_deletion(ap):
    pid = run(autopilot.review())["proposals"][0]
    run(autopilot.answer(pid, "yes", OWNER["id"]))


def test_a_campaign_left_without_ad_sets_is_deleted_at_three_am(ap):
    """2026-10-14: the ad sets went at 03:00, their campaigns hung on «Активно» with nothing in them."""
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    _aged(neighbour=ap.fb)
    _approve_deletion(ap)
    res = run(autopilot.deletions())
    assert res == {"deleted": 1, "kept": 0, "campaigns": 1}
    assert ap.fb.calls.index(("delete", ACC, ("as1",))) < ap.fb.calls.index(("delete", ACC, (CAMP,)))
    c = db.one("SELECT managed, deleted_at FROM fb_campaigns WHERE campaign_id=?", (CAMP,))
    assert c["managed"] == 0 and c["deleted_at"]
    assert db.one("SELECT executed FROM fb_journal WHERE event='campaign_deleted'")["executed"] == "удалена"
    assert any("Удалены пустые кампании" in t for t in sent_texts(ap.env))
    now = autopilot._now_msk()
    assert "Удалены пустые кампании" in autopilot.digest_text(now - timedelta(hours=1), now + timedelta(minutes=1))
    assert run(autopilot.deletions())["campaigns"] == 0        # once gone it is no longer ours to look at


def test_a_campaign_with_an_ad_set_still_in_it_is_kept(ap):
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    ap.fb.add("ad2", "as2", spend=0.2)
    _aged(neighbour=ap.fb)
    _approve_deletion(ap)
    assert run(autopilot.deletions())["campaigns"] == 0
    assert ("delete", ACC, (CAMP,)) not in ap.fb.calls


def test_an_ad_set_the_statistics_do_not_show_yet_keeps_its_campaign(ap):
    """A copy made at 14:00 is in the console and the database long before the statistics list it."""
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    _aged(neighbour=ap.fb)
    _approve_deletion(ap)
    run(autopilot.deletions())
    db.exe("UPDATE fb_campaigns SET managed=1, deleted_at=NULL WHERE campaign_id=?", (CAMP,))
    ap.fb.deleted.discard(CAMP)
    ap.fb.calls.clear()
    db.exe("INSERT INTO fb_adsets(adset_id, campaign_id, is_copy) VALUES ('copyset', ?, 1)", (CAMP,))
    real_live = ap.fb.live

    async def live_with_copy(account, ad_account):
        out = await real_live(account, ad_account)
        out["adsets"]["copyset"] = {"status": "PAUSED"}
        return out
    ap.fb.live = live_with_copy
    autopilot.bridge.live = live_with_copy
    assert run(autopilot.delete_empty_campaigns()) == []


def test_a_young_campaign_is_never_taken_for_empty(ap):
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    ap.fb.add("other_ad", "other_set", spend=1.0, campaign_id="120254600000000066")
    _approve_deletion(ap)
    run(autopilot.deletions())
    assert ("delete", ACC, (CAMP,)) not in ap.fb.calls       # created minutes ago: the statistics may lag


def test_a_campaign_nothing_is_known_about_is_never_taken_for_empty(ap):
    other = "120254700000000066"
    autopilot.manage(other, ACC, AD, "UZ // DemoOffer · fresh", 125, OWNER["id"])
    _aged(other, hours=30, neighbour=ap.fb)
    ap.fb.add("ad1", "as1", spend=0.2)
    real_live = ap.fb.live

    async def live_plus(account, ad_account):
        out = await real_live(account, ad_account)
        out["campaigns"][other] = {"status": "ACTIVE"}     # in the cabinet, but no statistics row, no ad set on file
        return out
    autopilot.bridge.live = live_plus
    assert run(autopilot.delete_empty_campaigns()) == []


def test_a_console_without_its_tables_deletes_no_campaign(ap):
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    _aged(neighbour=ap.fb)
    _approve_deletion(ap)
    ap.fb.live_missing = True
    run(autopilot.deletions())
    assert ("delete", ACC, (CAMP,)) not in ap.fb.calls


def test_a_campaign_facebook_kept_is_not_marked_deleted(ap):
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    _aged(neighbour=ap.fb)
    _approve_deletion(ap)
    run(autopilot.deletions())                         # the ad set goes; the campaign's own delete is ignored below
    db.exe("UPDATE fb_campaigns SET managed=1, deleted_at=NULL WHERE campaign_id=?", (CAMP,))
    ap.fb.deleted.discard(CAMP)
    ap.fb.ignore_writes = True
    assert run(autopilot.delete_empty_campaigns()) == []
    assert db.one("SELECT managed FROM fb_campaigns WHERE campaign_id=?", (CAMP,))["managed"] == 1
    assert db.q("SELECT * FROM fb_journal WHERE event='campaign_deleted' AND result='ошибка'")


# ---------------------------------------------------------------- the owner's rules of 2026-10-16

def test_an_adset_that_brought_nothing_goes_to_the_three_am_queue_without_a_question(ap):
    db.set_setting("fb_rules", "")                                   # today's defaults
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    res = run(autopilot.review())
    assert res["proposals"] == [] and len(res["queued"]) == 1
    assert not [t for t in sent_texts(ap.env) if "Разрешаете" in t]  # nobody was asked
    s = db.one("SELECT stage, delete_approved_at FROM fb_adsets WHERE adset_id='as1'")
    assert s["stage"] == R.TO_DELETE and s["delete_approved_at"]
    assert run(autopilot.deletions())["deleted"] == 1 and ("delete", ACC, ("as1",)) in ap.fb.calls


def test_a_lead_before_three_am_takes_an_unasked_deletion_back(ap):
    db.set_setting("fb_rules", "")
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    run(autopilot.review())
    ap.fb.ads["ad1"]["leads"] = 1                                     # Facebook saw a lead, Keitaro not yet
    assert run(autopilot.deletions()) == {"deleted": 0, "kept": 1, "campaigns": 0}
    assert not [c for c in ap.fb.calls if c[0] == "delete"]


def test_an_approved_deletion_of_an_adset_in_profit_is_called_off_at_three_am(ap):
    """2026-10-16: 11___120 had an approve and $18 profit and was queued over a CPL of $1.65."""
    ap.fb.add("ad1", "as1", spend=4.95, adset_status="PAUSED")
    ap.tracker["ad1"] = {"clicks": 40, "conversions": 3, "sales": 1, "sale_revenue": 23.0}
    run(autopilot.collect())
    db.exe("UPDATE fb_adsets SET stage=?, delete_approved_at='2026-10-15T23:30:00' WHERE adset_id='as1'", (R.TO_DELETE,))
    db.exe("INSERT INTO fb_proposals(id, adset_id, campaign_id, action, status, created_at) "
           "VALUES ('p1','as1',?,'delete_adset','approved','2026-10-15T23:00:00')", (CAMP,))
    assert run(autopilot.deletions())["kept"] == 1
    assert not [c for c in ap.fb.calls if c[0] == "delete"]
    assert "в плюсе" in db.one("SELECT result FROM fb_proposals WHERE id='p1'")["result"]


def test_a_campaign_in_profit_gets_its_copies_switched_on_by_itself(ap):
    db.set_setting("fb_rules", "")
    ap.fb.add("ad1", "as1", spend=3.0)
    ap.tracker["ad1"] = {"clicks": 100, "conversions": 3, "sales": 1, "sale_revenue": 20.0}
    run(autopilot.check())
    assert db.one("SELECT dup_enabled FROM fb_campaigns WHERE campaign_id=?", (CAMP,))["dup_enabled"] == 1
    assert db.one("SELECT reason FROM fb_journal WHERE event='duplication_on'")["reason"] == autopilot.AUTO_DUP
    assert run(autopilot.copies())["chosen"] == 1
    now = autopilot._now_msk()
    assert "включены сами" in autopilot.digest_text(now - timedelta(hours=1), now + timedelta(minutes=1))


def test_copies_a_person_switched_off_stay_off(ap):
    db.set_setting("fb_rules", "")
    ap.fb.add("ad1", "as1", spend=3.0)
    ap.tracker["ad1"] = {"clicks": 100, "conversions": 3, "sales": 1, "sale_revenue": 20.0}
    autopilot.set_duplication(CAMP, False, 1, OWNER["id"])
    run(autopilot.check())
    assert db.one("SELECT dup_enabled FROM fb_campaigns WHERE campaign_id=?", (CAMP,))["dup_enabled"] == 0


def test_a_campaign_without_an_approve_does_not_get_copies_by_itself(ap):
    db.set_setting("fb_rules", "")
    ap.fb.add("ad1", "as1", spend=3.0)
    ap.tracker["ad1"] = {"clicks": 100, "conversions": 3, "sales": 0, "sale_revenue": 0.0}
    run(autopilot.check())
    assert db.one("SELECT dup_enabled FROM fb_campaigns WHERE campaign_id=?", (CAMP,))["dup_enabled"] == 0


# ---------------------------------------------------------------- п. 4, 14-15: 14:00

def test_no_copies_until_a_person_switches_duplication_on(ap):
    ap.fb.add("ad1", "as1", spend=3.0)
    ap.tracker["ad1"] = {"clicks": 100, "conversions": 3, "sales": 1, "sale_revenue": 20.0}
    assert run(autopilot.copies())["chosen"] == 0


def test_copies_of_a_hooked_bundle_wait_for_midnight(ap):
    ap.fb.add("ad1", "as1", spend=3.0)
    ap.tracker["ad1"] = {"clicks": 100, "conversions": 3, "sales": 1, "sale_revenue": 20.0}
    autopilot.set_duplication(CAMP, True, 2, OWNER["id"])
    res = run(autopilot.copies())
    assert res["chosen"] == 1 and res["copies"] == 2
    copies = db.q("SELECT * FROM fb_adsets WHERE is_copy=1")
    assert len(copies) == 2 and all(c["launch_at"] and c["bundle"] == "as1" for c in copies)
    assert {c["copy_number"] for c in copies} == {1, 2}
    held = {i for c in ap.fb.calls if c[0] == "status" and c[3] == "stop" for i in c[2]}
    assert held == {c["adset_id"] for c in copies}    # made, then held until 00:00
    assert any("14:00" in t for t in sent_texts(ap.env))


def test_test_copies_count_while_nothing_is_profitable(ap):
    ap.fb.add("ad1", "as1", spend=3.0)
    ap.tracker["ad1"] = {"clicks": 100, "conversions": 3, "sales": 0, "sale_revenue": 0.0}
    autopilot.set_duplication(CAMP, True, 1, OWNER["id"])
    run(autopilot.copies())
    assert db.one("SELECT test_copies FROM fb_adsets WHERE adset_id='as1'")["test_copies"] == 1


def test_an_unprofitable_copy_extends_the_bundle_streak(ap):
    ap.fb.add("ad1", "as1", spend=3.0)
    ap.tracker["ad1"] = {"clicks": 100, "conversions": 3, "sales": 1, "sale_revenue": 20.0}
    autopilot.set_duplication(CAMP, True, 1, OWNER["id"])
    run(autopilot.copies())
    copy = db.one("SELECT * FROM fb_adsets WHERE is_copy=1")
    ad = next(a for a, r in ap.fb.ads.items() if r["adset_id"] == copy["adset_id"])
    ap.fb.ads[ad]["spend"] = 20.0
    ap.tracker[ad] = {"clicks": 300, "conversions": 12, "sales": 0, "sale_revenue": 0.0}
    run(autopilot.check())
    assert db.one("SELECT copy_verdict FROM fb_adsets WHERE adset_id=?", (copy["adset_id"],))["copy_verdict"] == \
        "unprofitable"
    assert db.one("SELECT unprofitable_streak FROM fb_adsets WHERE adset_id='as1'")["unprofitable_streak"] == 1


# ---------------------------------------------------------------- п. 21 and the clock

@pytest.mark.usefixtures("asking")
def test_unanswered_proposals_expire_into_the_journal(ap):
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]
    old = (datetime.now() - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%S")
    db.exe("UPDATE fb_proposals SET created_at=? WHERE id=?", (old, pid))
    autopilot.expire_old()
    j = db.q("SELECT * FROM fb_journal WHERE event='expired'")
    assert j and "подтверждение не получено, изменения не внесены" in j[-1]["executed"]


def test_every_check_is_journalled_with_the_brief_fields(ap):
    ap.fb.add("ad1", "as1", spend=0.3)
    run(autopilot.check())
    j = db.q("SELECT * FROM fb_journal WHERE event='check'")[-1]
    for col in ("ts", "campaign_id", "campaign_name", "adset_id", "adset_name", "status", "spend", "leads_fb",
                "leads", "sales", "revenue", "profit", "next_check_at"):
        assert j[col] is not None, col


def test_each_daily_job_runs_once_at_its_hour(ap, monkeypatch):
    ran = []
    for job in autopilot.JOBS:
        async def fake(job=job, **kw):
            ran.append(job)
            if job == "copies":
                return {"completed_campaign_ids": list(kw.get("campaign_ids") or [])}
        monkeypatch.setattr(autopilot, job, fake)
    monkeypatch.setattr(autopilot, "check", _no_sleep)
    day = datetime(2026, 10, 8)
    for h, m in ((0, 0), (0, 1), (3, 0), (14, 0), (14, 30), (23, 0), (23, 5)):
        run(autopilot.tick(day.replace(hour=h, minute=m)))
    assert ran == ["midnight", "deletions", "copies", "review"]


def test_checks_come_sooner_while_an_adset_is_close_to_a_stop(ap, monkeypatch):
    """FBTool's spend lags: at $0.54 the next check comes in 10 minutes, not 30."""
    ap.fb.add("ad1", "as1", spend=0.54)
    run(autopilot.check())
    assert db.get_setting("fb_check_soon") == "1"
    checks = []

    async def fake_check():
        checks.append(1)
    monkeypatch.setattr(autopilot, "check", fake_check)
    for job in autopilot.JOBS:
        monkeypatch.setattr(autopilot, job, _no_sleep)
    t0 = datetime(2026, 10, 8, 19, 0)
    db.set_setting("fb_last_check_at", t0.strftime("%Y-%m-%dT%H:%M:%S"))
    run(autopilot.tick(t0 + timedelta(minutes=9)))
    assert checks == []
    run(autopilot.tick(t0 + timedelta(minutes=10)))
    assert checks == [1]


def test_checks_go_back_to_every_half_hour_when_nothing_is_close(ap):
    ap.fb.add("ad1", "as1", spend=0.2)
    db.set_setting("fb_check_soon", "1")
    run(autopilot.check())
    assert not db.get_setting("fb_check_soon")
    j = db.q("SELECT ts, next_check_at FROM fb_journal WHERE event='check'")[-1]
    gap = datetime.fromisoformat(j["next_check_at"]) - datetime.fromisoformat(j["ts"])
    assert timedelta(minutes=29) < gap <= timedelta(minutes=30)


def test_copies_on_request_take_every_hooked_running_adset_and_wait_for_midnight(ap):
    """The owner on 2026-10-07: «сделай сразу копии подходящих адсетов и поставь запуск на 00:00»."""
    ap.fb.add("ad1", "as1", spend=2.77)
    ap.fb.add("ad2", "as2", spend=1.06)                                   # no lead: not copied
    ap.fb.add("ad3", "as3", spend=2.06, adset_status="PAUSED")            # stopped by п. 9: not copied
    ap.fb.add("ad4", "as4", spend=4.0)                                    # $2 a lead: over the limit
    ap.tracker["ad1"] = {"clicks": 40, "conversions": 4, "sales": 0, "sale_revenue": 0.0}
    ap.tracker["ad3"] = {"clicks": 20, "conversions": 1, "sales": 0, "sale_revenue": 0.0}
    ap.tracker["ad4"] = {"clicks": 30, "conversions": 2, "sales": 0, "sale_revenue": 0.0}
    res = run(autopilot.copy_now(OWNER["id"]))
    assert res["chosen"] == 1 and res["copies"] == 1
    assert [c for c in ap.fb.calls if c[0] == "copy"] == [("copy", ACC, "as1", 1)]
    copy = db.one("SELECT * FROM fb_adsets WHERE is_copy=1")
    assert copy["bundle"] == "as1" and copy["launch_at"].endswith("T00:00:00")
    assert ap.fb.ads[next(a for a, r in ap.fb.ads.items() if r["adset_id"] == copy["adset_id"])]["adset_status"] == "PAUSED"
    assert not db.q("SELECT * FROM fb_campaigns WHERE dup_enabled=1")   # a one-off, the 14:00 job stays off
    assert any("копии по запросу" in t and "на паузе до 00:00" in t for t in sent_texts(ap.env))
    started = run(autopilot._start_scheduled_copies())                   # what 00:00 does
    assert not started                                                    # not before midnight


def test_a_copy_that_never_shows_up_is_reported_not_registered(ap, monkeypatch):
    ap.fb.add("ad1", "as1", spend=2.77)
    ap.tracker["ad1"] = {"clicks": 40, "conversions": 4, "sales": 0, "sale_revenue": 0.0}

    async def lost_copy(account, adset_id, count=1, caller=""):
        ap.fb.calls.append(("copy", account, adset_id, count))
        return {"ok": True, "dry_run": False, "status": 200, "body": "0"}
    monkeypatch.setattr(bridge, "copy_adset", lost_copy)
    monkeypatch.setattr(autopilot, "COPY_WAIT_SECONDS", 0)
    res = run(autopilot.copy_now(OWNER["id"]))
    assert res["copies"] == 0 and not db.q("SELECT * FROM fb_adsets WHERE is_copy=1")
    assert any("копия не появилась" in t for t in sent_texts(ap.env))


def test_an_automatic_cpl_stop_comes_back_only_with_a_new_lead(ap):
    ap.fb.add("ad1", "as1", spend=4.55, leads_fb=3)
    ap.tracker["ad1"] = {"clicks": 60, "conversions": 3, "sales": 0, "sale_revenue": 0.0}
    assert len(run(autopilot.check())["acted"]) == 1                      # $1.517 a lead: stopped
    ap.fb.ads["ad1"]["spend"] = 4.47                                      # FBTool re-reads a few cents lower
    assert run(autopilot.check())["proposals"] == []
    ap.tracker["ad1"]["conversions"] = 4                                  # a real late lead
    pid = run(autopilot.check())["acted"][0]
    assert db.one("SELECT action, status FROM fb_proposals WHERE id=?", (pid,)) == {"action": "start_adset",
                                                                                  "status": "done"}


def test_a_dip_in_fbtools_cached_spend_does_not_lower_the_figures(ap):
    """Seen live: $2.20, then $1.19 for half an hour while FBTool refreshed, then $2.31. Spend never goes down."""
    ap.fb.add("ad1", "as1", spend=0.5)
    run(autopilot.check())
    ap.fb.ads["ad1"]["spend"] = 0.75
    assert len(run(autopilot.check())["acted"]) == 1          # $0.75 without a lead: stopped
    ap.fb.ads["ad1"]["spend"] = 0.4                            # the cache dips
    v = run(autopilot.collect())[0]
    assert v.spend == 0.75



@pytest.mark.usefixtures("asking")
def test_a_later_answer_is_rechecked_once_not_every_minute(ap, monkeypatch):
    """2026-10-08: the «Проверь позже» row stayed due after its re-check and the scheduler ran a check every minute."""
    ap.fb.add("ad1", "as1", spend=0.75)
    pid = run(autopilot.check())["proposals"][0]
    run(autopilot.answer(pid, "later", OWNER["id"]))
    p = db.one("SELECT recheck_at FROM fb_proposals WHERE id=?", (pid,))
    due = datetime.fromisoformat(p["recheck_at"]) + timedelta(minutes=1)
    db.set_setting("fb_last_check_at", (due - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S"))
    calls = []
    real = autopilot.check

    async def counted(send=True):
        calls.append(1)
        return await real(send)
    monkeypatch.setattr(autopilot, "check", counted)
    monkeypatch.setattr(autopilot, "_now_msk", lambda: due)
    run(autopilot.tick(due))
    assert len(calls) == 1
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (pid,))["status"] == "rechecked"
    run(autopilot.tick(due + timedelta(minutes=1)))
    assert len(calls) == 1                                  # no more checks until the regular half hour


def test_deleted_adsets_are_left_out_of_the_checks(ap):
    ap.fb.add("ad1", "as1", spend=0.75, adset_status="PAUSED")
    run(autopilot.collect())
    db.exe("UPDATE fb_adsets SET stage=? WHERE adset_id='as1'", (R.DELETED,))
    ap.fb.deleted.add("as1")            # confirmed absent in Facebook, still present in cached statistics
    assert run(autopilot.collect()) == []



def test_a_copy_judged_too_early_is_revised_when_it_turns_a_profit(ap):
    """2026-10-08: the 100_discount copy was «unprofitable» at 11 leads; its first approve came hours later."""
    ap.fb.add("ad1", "as1", spend=3.0)
    ap.tracker["ad1"] = {"clicks": 100, "conversions": 3, "sales": 1, "sale_revenue": 20.0}
    autopilot.set_duplication(CAMP, True, 1, OWNER["id"])
    run(autopilot.copies())
    copy = db.one("SELECT * FROM fb_adsets WHERE is_copy=1")
    ad = next(a for a, r in ap.fb.ads.items() if r["adset_id"] == copy["adset_id"])
    ap.fb.ads[ad].update(spend=9.0, adset_status="ACTIVE")
    ap.tracker[ad] = {"clicks": 300, "conversions": 11, "sales": 0, "sale_revenue": 0.0}
    run(autopilot.check())
    assert db.one("SELECT copy_verdict FROM fb_adsets WHERE adset_id=?", (copy["adset_id"],))["copy_verdict"] == "unprofitable"
    assert db.one("SELECT unprofitable_streak FROM fb_adsets WHERE adset_id='as1'")["unprofitable_streak"] == 1
    ap.tracker[ad].update(sales=1, sale_revenue=23.0)
    run(autopilot.check())
    assert db.one("SELECT copy_verdict FROM fb_adsets WHERE adset_id=?", (copy["adset_id"],))["copy_verdict"] == "profitable"
    assert db.one("SELECT unprofitable_streak FROM fb_adsets WHERE adset_id='as1'")["unprofitable_streak"] == 0


# ---------------------------------------------------------------- 2026-10-10: everything automatic, a digest every 6 h

def _digest_mode():
    db.set_setting("fb_notify_mode", "")


def test_the_ad_of_an_unapproved_adset_comes_back_on_its_own_when_an_approve_makes_it_profitable(ap):
    """п. 12-13 end to end without a single «Да»: paused at 13 leads, started again once an approve pays it off."""
    ap.fb.add("ad1", "as1", spend=18.0, leads_fb=13)
    ap.tracker["ad1"] = {"clicks": 400, "conversions": 13, "sales": 0, "sale_revenue": 0.0}
    run(autopilot.check())
    assert db.one("SELECT stage FROM fb_adsets WHERE adset_id='as1'")["stage"] == R.WAIT_APPROVE
    ap.tracker["ad1"].update(sales=1, sale_revenue=23.0)
    res = run(autopilot.check())
    assert len(res["acted"]) == 1 and res["proposals"] == []
    assert [c for c in ap.fb.calls if c[0] == "status"][-1] == ("status", ACC, ("ad1",), "start")
    assert db.one("SELECT stage FROM fb_adsets WHERE adset_id='as1'")["stage"] == R.HOOKED


def test_actions_wait_for_the_digest_instead_of_a_message_each(ap):
    _digest_mode()
    ap.fb.add("ad1", "as1", spend=0.75)
    ap.fb.add("ad2", "as2", spend=4.0, leads_fb=5)
    ap.tracker["ad2"] = {"clicks": 80, "conversions": 5, "sales": 1, "sale_revenue": 23.0}
    res = run(autopilot.check())
    assert len(res["acted"]) == 1 and not sent_texts(ap.env)          # the stop is done, nobody is messaged yet
    now = autopilot._now_msk()
    slot = now.replace(hour=now.hour - now.hour % 6, minute=12)
    db.set_setting("fb_digest_last_at", autopilot._iso(now - timedelta(hours=6)))
    assert run(autopilot.digest_if_due(slot if slot > now else slot + timedelta(hours=6)))
    text = sent_texts(ap.env)[-1]
    assert "Автопилот FB" in text and "Остановлены адсеты (1)" in text and "$0.75, лидов 0" in text
    assert "Лучшие сейчас" in text and "апрувов 1" in text
    later = slot + timedelta(minutes=30) if slot > now else slot + timedelta(hours=6, minutes=30)
    assert not run(autopilot.digest_if_due(later))                     # one digest per slot


def test_a_failed_action_is_sent_at_once_but_not_at_every_check(ap):
    _digest_mode()
    ap.fb.add("ad1", "as1", spend=0.75)
    ap.fb.ignore_writes = True
    run(autopilot.check())
    run(autopilot.check())
    alerts = [t for t in sent_texts(ap.env) if "Попробую снова" in t]
    assert len(alerts) == 1
    assert len([c for c in ap.fb.calls if c[0] == "status"]) == 1       # cooldown suppresses a duplicate


def test_the_daily_jobs_report_through_the_digest(ap):
    _digest_mode()
    ap.fb.add("ad1", "as1", spend=0.8, adset_status="PAUSED")
    run(autopilot.collect())
    assert run(autopilot.midnight())["started"] == 1
    assert not sent_texts(ap.env)
    text = autopilot.digest_text(autopilot._now_msk() - timedelta(hours=1), autopilot._now_msk() + timedelta(minutes=1))
    assert "00:00: включено адсетов 1" in text


def test_a_quiet_period_sends_no_digest(ap):
    _digest_mode()
    now = autopilot._now_msk()
    assert autopilot.digest_text(now - timedelta(hours=6), now) == ""


def test_deleting_still_asks_at_23(ap):
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    run(autopilot.collect())
    res = run(autopilot.review())
    assert len(res["proposals"]) == 1
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (res["proposals"][0],))["status"] == "pending"
    assert not [c for c in ap.fb.calls if c[0] == "delete"]


def test_an_ad_paused_by_hand_at_thirteen_leads_waits_for_an_approve(ap):
    """2026-10-10: ads with 15 and 33 leads and no approve were paused in FBTool by hand; п. 13 never saw them."""
    db.set_setting("fb_rules", db.jdump({**BEFORE_16, "auto_actions": []}))
    ap.fb.add("ad1", "as1", spend=18.0, leads_fb=13)
    ap.tracker["ad1"] = {"clicks": 400, "conversions": 13, "sales": 0, "sale_revenue": 0.0}
    pid = run(autopilot.check())["proposals"][0]                  # the question of п. 12, never answered
    db.set_setting("fb_rules", db.jdump(BEFORE_16))
    ap.fb.ads["ad1"]["status"] = "PAUSED"                          # somebody paused the ad in FBTool
    res = run(autopilot.check())
    assert res["acted"] == [] and not [c for c in ap.fb.calls if c[0] == "status"]
    s = db.one("SELECT stage, ad_paused_at FROM fb_adsets WHERE adset_id='as1'")
    assert s["stage"] == R.WAIT_APPROVE and s["ad_paused_at"]
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (pid,))["status"] == "expired"
    assert db.q("SELECT * FROM fb_journal WHERE event='manual_pause'")
    ap.tracker["ad1"].update(sales=1, sale_revenue=23.0)           # the approve pays it off: back on by itself
    assert len(run(autopilot.check())["acted"]) == 1
    assert [c for c in ap.fb.calls if c[0] == "status"][-1] == ("status", ACC, ("ad1",), "start")


def test_a_question_left_open_about_an_action_now_automatic_is_closed(ap):
    db.set_setting("fb_rules", db.jdump({**BEFORE_16, "auto_actions": []}))
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    ap.tracker["ad1"] = {"clicks": 30, "conversions": 1, "sales": 0, "sale_revenue": 0.0}
    pid = run(autopilot.check())["proposals"][0]                   # «включить адсет?», never answered
    db.set_setting("fb_rules", db.jdump(BEFORE_16))
    ap.tracker["ad1"]["conversions"] = 0                            # the lead turned out to be a duplicate
    run(autopilot.check())
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (pid,))["status"] == "expired"


def test_an_adset_started_again_after_a_stop_is_stopped_again_at_once(ap):
    """2026-10-10: stopped at CPL $1.64, started by «Да» at $0.82, ran on at $2.03 - the quiet hours held the stop."""
    ap.fb.add("ad1", "as1", spend=3.3, leads_fb=2)
    ap.tracker["ad1"] = {"clicks": 60, "conversions": 2, "sales": 0, "sale_revenue": 0.0}
    assert len(run(autopilot.check())["acted"]) == 1                    # $1.65 a lead: stopped
    stopped = (autopilot._now_msk() - timedelta(minutes=40)).strftime("%Y-%m-%dT%H:%M:%S")
    db.exe("UPDATE fb_proposals SET executed_at=? WHERE action='stop_adset'", (stopped,))
    ap.fb.ads["ad1"]["adset_status"] = "ACTIVE"                          # switched on again (00:00, «Да»)
    autopilot.journal("midnight", None, adset_id="as1", executed="включён")
    ap.fb.ads["ad1"]["spend"] = 4.0
    assert len(run(autopilot.check())["acted"]) == 1                    # not three hours later
    assert len([c for c in ap.fb.calls if c[0] == "status"]) == 2


@pytest.mark.usefixtures("asking")
def test_wait_on_a_deletion_keeps_the_adset_paused_at_midnight_and_does_not_silence_a_stop(ap):
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    pid = run(autopilot.review())["proposals"][0]
    run(autopilot.answer(pid, "hold", OWNER["id"]))
    res = run(autopilot.midnight())
    assert res["started"] == 0 and res["held"] == 1                      # «Подожди» = keep it as it is: paused
    db.set_setting("fb_rules", db.jdump(BEFORE_16))                                       # stops automatic again
    ap.fb.ads["ad1"]["adset_status"] = "ACTIVE"                          # somebody switches it on anyway
    assert len(run(autopilot.check())["acted"]) == 1                    # the п. 8 stop is not held by that «Подожди»


def test_a_digest_telegram_did_not_take_goes_out_the_next_minute(ap, monkeypatch):
    _digest_mode()
    ap.fb.add("ad1", "as1", spend=0.75)
    run(autopilot.check())
    from app import notifications, telegram
    down = {"on": True}

    async def notify(chat_id, text, keyboard=None):
        if down["on"]:
            raise telegram.TelegramError("sendMessage: test outage")
        return {"message_id": 1, "chat": {"id": chat_id}, "text": text}
    monkeypatch.setattr(telegram, "send", notify)
    now = autopilot._now_msk()
    slot = now.replace(hour=now.hour - now.hour % 6, minute=12)
    at = slot if slot > now else slot + timedelta(hours=6)
    db.set_setting("fb_digest_last_at", autopilot._iso(now - timedelta(hours=6)))
    assert not run(autopilot.digest_if_due(at))
    down["on"] = False
    assert run(autopilot.digest_if_due(at + timedelta(minutes=1)))
    assert not run(autopilot.digest_if_due(at + timedelta(minutes=2)))


def test_the_day_stop_end_to_end(ap):
    """Today's spend and leads come from the last check before 00:00: $11.40 lifetime, $5.40 of it today, no lead."""
    ap.fb.add("ad1", "as1", spend=6.0, leads_fb=10)
    ap.tracker["ad1"] = {"clicks": 300, "conversions": 10, "sales": 0, "sale_revenue": 0.0}
    run(autopilot.check())                                              # yesterday's last check
    yesterday = (autopilot._now_msk() - timedelta(days=1)).strftime("%Y-%m-%dT23:50:00")
    db.exe("UPDATE fb_journal SET ts=? WHERE event='check'", (yesterday,))
    ap.fb.ads["ad1"]["spend"] = 11.4
    res = run(autopilot.check())
    assert len(res["acted"]) == 1 and ("status", ACC, ("as1",), "stop") in ap.fb.calls
    p = db.one("SELECT rule, reason FROM fb_proposals WHERE id=?", (res["acted"][0],))
    assert p["rule"] == R.DAY_RULE and "$5.40" in p["reason"]
    assert db.one("SELECT stage FROM fb_adsets WHERE adset_id='as1'")["stage"] == R.DAY_PAUSED
    assert run(autopilot.review())["proposals"] == []                 # not a deletion candidate
    m = run(autopilot.midnight())
    assert m["started"] == 1 and db.one("SELECT stage FROM fb_adsets WHERE adset_id='as1'")["stage"] == R.HOOKED
    assert any("доп. правило" in t for t in sent_texts(ap.env))


def test_an_unanswered_deletion_is_asked_again_and_the_adset_stays_paused_over_midnight(ap):
    """п. 11, 2026-10-10: yesterday's question was still open at 23:00 (so not asked again), expired minutes later,
    and 00:00 switched the ad set back on."""
    ap.fb.add("ad1", "as1", spend=0.9, adset_status="PAUSED")
    old = run(autopilot.review())["proposals"][0]
    day_ago = (autopilot._now_msk() - timedelta(hours=23, minutes=59)).strftime("%Y-%m-%dT%H:%M:%S")
    db.exe("UPDATE fb_proposals SET created_at=? WHERE id=?", (day_ago, old))
    new = run(autopilot.review())["proposals"]
    assert len(new) == 1 and new[0] != old
    assert db.one("SELECT status FROM fb_proposals WHERE id=?", (old,))["status"] == "expired"
    assert any("задан заново" in t for t in sent_texts(ap.env))
    autopilot.expire_old()                                         # the next check: the new one is still open
    res = run(autopilot.midnight())
    assert res["started"] == 0 and res["held"] == 1
    assert not [c for c in ap.fb.calls if c[0] == "status"]


def test_a_campaign_can_run_on_its_own_thresholds(ap):
    """UK Iceland sells straight to a sale: its own stop ($1 without a sale) and max cost per sale ($3), not the global
    $0.60 / $1.50. Keitaro counts each sale as a conversion, so v.leads is the sale count and the brief's CPL fits."""
    db.set_setting("fb_rules_overrides", db.jdump({"125": {"spend_no_leads": 1.0, "max_cpl": 3.0}}))
    ap.fb.add("ad1", "as1", spend=0.80)                                   # no sale yet
    assert run(autopilot.check())["acted"] == []                          # global $0.60 would stop; override keeps it
    assert not [c for c in ap.fb.calls if c[0] == "status"]
    ap.fb.ads["ad1"]["spend"] = 2.50
    ap.tracker["ad1"] = {"clicks": 50, "conversions": 1, "sales": 1, "sale_revenue": 5.0}
    assert run(autopilot.check())["acted"] == []                          # $2.50 a sale: global п.9 stops, $3 keeps
    assert not [c for c in ap.fb.calls if c[0] == "status"]
    db.set_setting("fb_rules_overrides", "")                              # without the override, $0.80 no sale stops
    ap.fb.ads["ad1"]["spend"] = 0.80
    ap.tracker["ad1"] = {"clicks": 50, "conversions": 0, "sales": 0, "sale_revenue": 0.0}
    assert len(run(autopilot.check())["acted"]) == 1
    assert ("status", ACC, ("as1",), "stop") in ap.fb.calls


# ---------------------------------------------------------------- the bridge client

def test_a_read_on_a_dropped_connection_is_sent_again_a_write_never(env, monkeypatch):
    """2026-10-16: the console read before an upload hit a connection the bridge had closed; the creative failed."""
    import httpx
    sent = []

    def handler(request):
        sent.append(request.method)
        if len(sent) == 1:
            raise httpx.ReadError("connection reset", request=request)
        return httpx.Response(200, json={"ok": True})

    from app import config
    monkeypatch.setattr(config.settings, "bridge_url", "http://fbtool-bridge:8080")
    monkeypatch.setattr(config.settings, "bridge_secret", "s")
    monkeypatch.setattr(bridge, "transport", httpx.MockTransport(handler))
    run(bridge.reset_client())
    assert run(bridge.call("GET", "/state")) == {"ok": True} and sent == ["GET", "GET"]
    sent.clear()
    with pytest.raises(bridge.BridgeError, match="ReadError"):
        run(bridge.call("POST", "/launch", json={}))
    assert sent == ["POST"]                                   # an upload is never sent twice
    run(bridge.reset_client())


def test_deletions_isolates_parent_check_bridge_error(ap, monkeypatch):
    """A broken FBTool account failing in _parent_block_reason must not abort deletions for healthy accounts."""
    bad_acc, bad_ad, bad_camp = "19034351", "999", "888888"
    autopilot.manage(bad_camp, bad_acc, bad_ad, "Bad", 125, OWNER["id"])
    ap.fb.add("ad_ok", "as_ok", spend=0.9, adset_status="PAUSED")
    db.exe("INSERT INTO fb_adsets(adset_id, campaign_id, account, ad_account, name, stage, delete_approved_at) VALUES (?,?,?,?,?,?,?)",
           ("as_bad", bad_camp, bad_acc, bad_ad, "Bad adset", R.TO_DELETE, "2026-12-10T10:00:00"))
    db.exe("INSERT INTO fb_adsets(adset_id, campaign_id, account, ad_account, name, stage, delete_approved_at) VALUES (?,?,?,?,?,?,?)",
           ("as_ok", CAMP, ACC, AD, "OK adset", R.TO_DELETE, "2026-12-10T10:00:00"))
    db.exe("INSERT INTO fb_proposals(id, adset_id, campaign_id, account, action, rule, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
           ("p_ok", "as_ok", CAMP, ACC, "delete_adset", "11", "approved", "2026-12-10T10:00:00"))

    async def failing_parent(v, live=None, starting=False):
        if v.account == bad_acc:
            raise bridge.BridgeError("Meta token expired for bad account")
        return ""

    monkeypatch.setattr(autopilot, "_parent_block_reason", failing_parent)
    res = run(autopilot.deletions())
    assert res["deleted"] == 1
    assert ("delete", ACC, ("as_ok",)) in ap.fb.calls
    assert db.one("SELECT status FROM fb_proposals WHERE id='p_ok'")["status"] == "done"


def test_empty_campaigns_isolates_stats_bridge_error(ap, monkeypatch):
    """BridgeError in bridge.stats for one broken account must not abort empty_campaigns() for others."""
    bad_acc, bad_ad, bad_camp = "19034351", "999", "888888"
    autopilot.manage(bad_camp, bad_acc, bad_ad, "Bad", 125, OWNER["id"])
    old_ts = (autopilot._now_msk() - timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%S")
    db.exe("UPDATE fb_campaigns SET created_at=? WHERE campaign_id IN (?,?)", (old_ts, CAMP, bad_camp))
    # Healthy campaign CAMP has an inactive/deleted adset in DB and empty console tables
    db.exe("INSERT INTO fb_adsets(adset_id, campaign_id, account, ad_account, name, stage) VALUES (?,?,?,?,?,?)",
           ("as_gone", CAMP, ACC, AD, "Gone adset", R.DELETED))
    # Active ad on another campaign keeps live_camp alive and keeps sets/ads non-empty in FakeBridge
    ap.fb.add("ad_keep", "as_keep", campaign_id="other_camp", adset_status="ACTIVE")
    ap.fb.deleted.add("as_gone")
    # Put an inactive/active row in stats? Better: return live with non-empty sets/ads for ACC and CAMP present
    orig_live = ap.fb.live
    async def live_with_empty_camp(account, ad_account):
        out = await orig_live(account, ad_account)
        out["campaigns"][CAMP] = {"status": "ACTIVE"}
        return out
    async def stats_with_bad_account(account, dates="", ad_account="all", level="ad"):
        if account == bad_acc:
            raise bridge.BridgeError("stats unavailable")
        return {"rows": []}
    monkeypatch.setattr(bridge, "live", live_with_empty_camp)
    monkeypatch.setattr(bridge, "stats", stats_with_bad_account)

    found = run(autopilot.empty_campaigns())
    assert [c["campaign_id"] for c in found] == [CAMP]


def test_prune_journal_keeps_latest_peak_spend_and_non_check_events(env):
    """prune_journal deletes only old intermediate 'check' rows while keeping latest, max-spend, and audit events."""
    now = datetime(2026, 12, 16, 12, 0, 0)
    old_1 = (now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%S")
    old_2 = (now - timedelta(days=19)).strftime("%Y-%m-%dT%H:%M:%S")
    recent = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S")
    # Old peak spend (must stay), old low spend (must go), recent check (must stay), non-check event (must stay)
    db.exe("INSERT INTO fb_journal(ts, event, campaign_id, adset_id, spend) VALUES (?,?,?,?,?)", (old_1, "check", "c1", "a1", 50.0))
    db.exe("INSERT INTO fb_journal(ts, event, campaign_id, adset_id, spend) VALUES (?,?,?,?,?)", (old_2, "check", "c1", "a1", 10.0))
    db.exe("INSERT INTO fb_journal(ts, event, campaign_id, adset_id, spend) VALUES (?,?,?,?,?)", (old_2, "auto", "c1", "a1", 10.0))
    # For a2: both checks are old; higher spend must survive as peak, newer id must survive as latest
    db.exe("INSERT INTO fb_journal(ts, event, campaign_id, adset_id, spend) VALUES (?,?,?,?,?)", (old_1, "check", "c2", "a2", 30.0))
    db.exe("INSERT INTO fb_journal(ts, event, campaign_id, adset_id, spend) VALUES (?,?,?,?,?)", (old_1, "check", "c2", "a2", 5.0))
    db.exe("INSERT INTO fb_journal(ts, event, campaign_id, adset_id, spend) VALUES (?,?,?,?,?)", (old_2, "check", "c2", "a2", 12.0))
    db.exe("INSERT INTO fb_journal(ts, event, campaign_id, adset_id, spend) VALUES (?,?,?,?,?)", (recent, "check", "c1", "a1", 25.0))

    deleted = autopilot.prune_journal(keep_days=14, batch_limit=100, now=now)
    assert deleted == 2
    a1_checks = db.q("SELECT spend, ts FROM fb_journal WHERE event='check' AND adset_id='a1' ORDER BY id")
    assert [r["spend"] for r in a1_checks] == [50.0, 25.0]
    a2_checks = db.q("SELECT spend FROM fb_journal WHERE event='check' AND adset_id='a2' ORDER BY id")
    assert [r["spend"] for r in a2_checks] == [30.0, 12.0]
    assert len(db.q("SELECT id FROM fb_journal WHERE event='auto'")) == 1

