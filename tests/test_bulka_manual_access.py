import asyncio
from contextlib import closing
import io
import json
import sqlite3
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

from app import access, bridge, bulka, bulka_stats, cabinets, config, db, fbtool, providers, semantics
from app import bulka_manual_access as manual
from tests.conftest import BUYER, OWNER, BUYER2


LEGACY, META, EXT = "177777", "900000001", "con_manual"
FIRST, SECOND = "711111", "722222"
BASE = "/api/fb/bulka"
MANIFEST = {"source":"FB Tool","source_profile_id":LEGACY,"meta_profile_id":META,
            "source_cabinets":[SECOND,FIRST],"claimed_in_kt_pilot":[FIRST]}


def signed(user):
    return {"X-Init-Data":access.sign_init_data(user, config.settings.bot_token)}


def boot():
    return manual.Source.from_manifest(MANIFEST)


class FixtureService:
    def __init__(self):
        self.profiles = [{"id":EXT,"name":"Identical public name","account_id":META,"status":"1"}]
        self.catalog = [FIRST,SECOND]
        self.calls = []
        self.mutations = []
        self.after_inventory = None
        self.jobs = {}

    def reply(self, request):
        assert request.url.host == "bulka.example.test" and request.headers["X-API-Key"] == "test-key-not-live"
        verb, path = request.method, request.url.path.removeprefix("/api/")
        self.calls.append((verb,path))
        if path == "get-accounts":
            result = {str(i):row for i,row in enumerate(self.profiles)}
        elif path == "get-adaccounts":
            result = {"data":[{"id":"act_"+i,"account_id":i,"name":"cab "+i,"currency":"USD"} for i in self.catalog]}
            if self.after_inventory:
                func,self.after_inventory = self.after_inventory,None
                func()
        elif path == "get-presets":
            result = {"items":[{"id":"preset_QA","version":1,"name":"QA","objective":"OUTCOME_TRAFFIC"}]}
        elif verb == "POST" and path == "launch":
            body = json.loads(request.content)
            self.mutations.append(body)
            if "preset_id" in body:
                assert body["runtime_overrides"]["status"] == "PAUSED"
                slot = str(len(self.mutations))
                result = {"success":True,"valid":True,"would_execute":False,"status":"planned","delivery_status":"PAUSED",
                          "total":1,"plan_id":"plan_"+slot,"request_hash":"d"*64}
            else:
                plan = body["plan_id"]
                result = {"job_id":"job_"+plan,"plan_id":plan,"type":"launch","status":"completed","success":True,
                          "unknown_outcome":False,"delivery_status":"PAUSED","created_objects":[],"results":[]}
                self.jobs[plan]=result
        else:
            pytest.fail(f"unexpected provider request {verb} {path}")
        return httpx.Response(200,json={**result,"requestsLeft":250})


@pytest.fixture
def stand(env, monkeypatch):
    from app.main import app
    for user in (BUYER,BUYER2,OWNER):
        access.touch_user(user)
    for user in (BUYER,BUYER2):
        access.set_role(user["id"],"buyer",[4],OWNER["id"])
    db.set_setting("write_enabled","1")
    db.exe("INSERT INTO fb_accounts(id,name,status,updated_at) VALUES (?,?,?,?)",(LEGACY,"Identical public name","1",db.now()))
    cabinets.claim(BUYER["id"],LEGACY,FIRST)
    for i in range(6):
        db.exe("INSERT INTO fb_campaigns(campaign_id,account,ad_account,managed) VALUES (?,?,?,1)",(str(210000+i),LEGACY,FIRST))
    monkeypatch.setattr(config.settings,"bulka_api_key","test-key-not-live")
    upstream = FixtureService()
    monkeypatch.setattr(bulka,"transport",httpx.MockTransport(upstream.reply))
    def unexpected(_):
        pytest.fail("manual cabinet operation contacted FBTool")
    monkeypatch.setattr(fbtool,"transport",httpx.MockTransport(unexpected))
    monkeypatch.setattr(bridge,"transport",httpx.MockTransport(unexpected))
    with TestClient(app) as client:
        yield client,upstream


def apply():
    source = boot()
    before = asyncio.run(manual.preflight(source))
    return asyncio.run(manual.link(source,before["receipt"]))


def details(client, who):
    r = client.get(BASE+"/ad-accounts",headers=signed(who),params={"account":EXT})
    assert r.status_code == 200,r.text
    return {i["id"]:i for i in r.json()["ad_accounts"]}


def plan(client, who, cabinet=FIRST, key="qa-manual-browser-01"):
    return client.post(BASE+"/launch/plan",headers=signed(who),json={
        "account":EXT,"ad_accounts":[cabinet],"preset_id":"preset_QA","expected_template_version":1,
        "request_id":key,"runtime_overrides":{"destination_url":"https://qa.example/offer","page_id":"981234","media_ids":["img_qa"]}})


def confirm(client, who, plan_id):
    return client.post(BASE+"/launch/confirm",headers=signed(who),json={"plan_id":plan_id})


def authoritative_state():
    return {k:db.q("SELECT * FROM "+k+" ORDER BY 1") for k in ("fb_accounts","fb_cabinets","fb_campaigns","fb_bulka_bindings",
                                                               "fb_ads","fb_stats","fb_bulka_metrics")}


def test_preflight_has_no_db_write_and_link_is_explicit_atomic_and_repeatable(stand):
    _,upstream = stand
    snapshot = authoritative_state()
    source = boot()
    with closing(sqlite3.connect(config.settings.db_path)) as witness:
        before_version=witness.execute("PRAGMA data_version").fetchone()[0]
        check = asyncio.run(manual.preflight(source,EXT))
        assert witness.execute("PRAGMA data_version").fetchone()[0] == before_version
    assert check["linked"] is False and check["expected_cabinets"] == sorted([FIRST,SECOND])
    assert db.q("SELECT * FROM fb_bulka_manual_cabinets") == [] and authoritative_state() == snapshot
    assert upstream.calls == [("GET","get-accounts"),("GET","get-adaccounts")]
    with pytest.raises(manual.Blocked,match="Квитанция"):
        asyncio.run(manual.link(source,"f"*64))
    assert not db.q("SELECT * FROM fb_bulka_manual_cabinets")
    linked = asyncio.run(manual.link(source,check["receipt"]))
    assert linked["linked"] and linked["created"]
    assert not asyncio.run(manual.link(source,check["receipt"]))["created"]
    row, = db.q("SELECT * FROM fb_bulka_manual_cabinets")
    assert (row["external_id"],row["legacy_account"],row["meta_profile_id"],row["cabinet"]) == (EXT,LEGACY,META,FIRST)
    assert "user_id" not in row and authoritative_state() == snapshot and not upstream.mutations
    assert providers.bulka_account_id(EXT) == "bulka:"+EXT and providers.bulka_external_id(LEGACY) is None
    assert cabinets.accounts_in_use() == [LEGACY]


@pytest.mark.parametrize("damage", ["empty","same_name_wrong_meta","hidden_meta","duplicate","unknown_cabinet",
                                    "missing_cabinet","duplicate_cabinet","missing_claim","conflicting_owner","full_binding"])
def test_blocked_preflight_never_creates_any_binding(stand, damage):
    _,s=stand
    if damage=="empty":s.profiles=[]
    elif damage=="same_name_wrong_meta":s.profiles[0]["account_id"]="111111"
    elif damage=="hidden_meta":s.profiles[0]["account_id"]=""
    elif damage=="duplicate":s.profiles.append({**s.profiles[0],"id":"con_other"})
    elif damage=="unknown_cabinet":s.catalog.append("733333")
    elif damage=="missing_cabinet":s.catalog.remove(SECOND)
    elif damage=="duplicate_cabinet":s.catalog.append(FIRST)
    elif damage=="missing_claim":db.exe("DELETE FROM fb_cabinets WHERE account=?",(LEGACY,))
    elif damage=="conflicting_owner":
        db.exe("INSERT INTO fb_cabinets(account,ad_account,user_id,added_at) VALUES (?,?,?,?)",("999999",FIRST,BUYER2["id"],db.now()))
    else:
        db.exe("INSERT INTO fb_bulka_bindings(account,external_id,meta_profile_id,bound_at) VALUES (?,?,?,?)",(LEGACY,EXT,META,db.now()))
    before=authoritative_state()
    with pytest.raises(manual.Blocked):
        asyncio.run(manual.preflight(boot(),EXT))
    assert not db.q("SELECT * FROM fb_bulka_manual_cabinets") and authoritative_state()==before and not s.mutations


def test_wrong_target_id_and_unknown_manifest_fields_fail_closed(stand):
    _,s=stand
    with pytest.raises(manual.Blocked):
        manual.Source.from_manifest({**MANIFEST,"access_token":"sample-private"})
    with pytest.raises(manual.Blocked):
        manual.Source.from_manifest(MANIFEST,SECOND)
    with pytest.raises(manual.Blocked):
        asyncio.run(manual.preflight(boot(),"con_other"))
    assert not db.q("SELECT * FROM fb_bulka_manual_cabinets") and not s.mutations


def test_stale_owner_receipt_cannot_be_applied_and_missing_db_is_not_created(stand,tmp_path,monkeypatch):
    before=asyncio.run(manual.preflight(boot()))
    db.exe("UPDATE fb_cabinets SET user_id=? WHERE account=?",(BUYER2["id"],LEGACY))
    with pytest.raises(manual.Blocked,match="Квитанция"):
        asyncio.run(manual.link(boot(),before["receipt"]))
    assert not db.q("SELECT * FROM fb_bulka_manual_cabinets")
    nonexistent=tmp_path/"absent.sqlite"
    monkeypatch.setattr(config.settings,"db_path",str(nonexistent))
    with pytest.raises(sqlite3.OperationalError):
        asyncio.run(manual.preflight(boot()))
    assert not nonexistent.exists()


def test_manual_launch_stays_in_bulka_and_keeps_source_authority(stand):
    client,s=stand
    apply()
    prior=authoritative_state()
    available=details(client,BUYER)
    assert available[FIRST]["mine"] and available[FIRST]["can_launch"] and not available[FIRST]["can_release"]
    assert available[SECOND]["available"] and not available[SECOND]["mine"] and not available[SECOND]["can_launch"]
    assert FIRST not in details(client,BUYER2)
    for who in (BUYER,BUYER2,OWNER):
        req={"account":EXT,"ad_account":FIRST}
        assert client.post(BASE+"/cabinets/claim",headers=signed(who),json=req).status_code==409
        assert client.post(BASE+"/cabinets/release",headers=signed(who),json=req).status_code==409
    assert plan(client,BUYER2).status_code==403 and plan(client,BUYER,SECOND).status_code==403
    p=plan(client,BUYER)
    assert p.status_code==200 and p.json()["status"]=="prepared",p.text
    result=confirm(client,BUYER,p.json()["plan_id"])
    assert result.status_code==200 and result.json()["provider_status"]=="completed"
    assert confirm(client,BUYER,p.json()["plan_id"]).json()["job_id"]==result.json()["job_id"] and len(s.jobs)==1
    assert s.mutations[0]["runtime_overrides"]["connection_id"]==EXT
    assert s.mutations[0]["runtime_overrides"]["account_ids"]==["act_"+FIRST]
    assert authoritative_state()==prior and cabinets.accounts_in_use()==[LEGACY]
    assert len(db.q("SELECT * FROM fb_campaigns WHERE account=? AND managed=1",(LEGACY,)))==6
    req={"account":EXT,"ad_account":SECOND}
    assert client.post(BASE+"/cabinets/claim",headers=signed(BUYER2),json=req).status_code==200
    assert details(client,BUYER2)[SECOND]["can_release"] and details(client,BUYER2)[SECOND]["can_launch"]
    assert cabinets.owner_of("bulka:"+EXT,SECOND)["user_id"]==BUYER2["id"]
    assert client.post(BASE+"/cabinets/release",headers=signed(BUYER2),json=req).status_code==200


def test_current_legacy_owner_drives_eligibility_and_no_takeover_on_release(stand):
    client,s=stand
    apply()
    p=plan(client,BUYER).json()
    def transfer():
        db.exe("UPDATE fb_cabinets SET user_id=? WHERE account=? AND ad_account=?",(BUYER2["id"],LEGACY,FIRST))
    s.after_inventory=transfer
    assert confirm(client,BUYER,p["plan_id"]).status_code==403 and not s.jobs
    assert FIRST not in details(client,BUYER) and details(client,BUYER2)[FIRST]["mine"]
    assert client.get(BASE+"/launch/"+p["plan_id"],headers=signed(BUYER2)).status_code==404
    db.exe("DELETE FROM fb_cabinets WHERE account=? AND ad_account=?",(LEGACY,FIRST))
    for who in (BUYER,BUYER2,OWNER):
        assert plan(client,who).status_code==403
        assert client.post(BASE+"/cabinets/claim",headers=signed(who),json={"account":EXT,"ad_account":FIRST}).status_code==409
    assert not s.jobs


def test_source_released_during_client_slot_wait_never_posts_confirm(stand,monkeypatch):
    client,s=stand
    apply()
    p=plan(client,BUYER).json()
    class Slots:
        def __init__(self):
            self.count=0
        async def __aenter__(self):
            self.count+=1
            # get-adaccounts, get-accounts, then the pending launch submission.
            if self.count==3:
                db.exe("DELETE FROM fb_cabinets WHERE account=? AND ad_account=?",(LEGACY,FIRST))
        async def __aexit__(self,*_):
            pass
    slots=Slots()
    monkeypatch.setattr(bulka,"_slots",slots)
    r=confirm(client,BUYER,p["plan_id"])
    assert r.status_code==403 and slots.count==3 and len(s.mutations)==1 and not s.jobs
    assert db.one("SELECT status FROM bulka_launch_plans WHERE id=?",(p["plan_id"],))["status"]=="rejected"


def test_original_catalog_background_route_and_provider_specific_statistics(stand,monkeypatch):
    client,s=stand
    day=semantics.today()
    source_reads=[]
    def legacy_transport(request):
        source_reads.append(request.url.path)
        assert request.url.path=="/accounts" and request.method=="GET"
        return httpx.Response(200,json={"accounts":[{"id":LEGACY,"name":"FB team profile","allowed":True}]})
    monkeypatch.setattr(config.settings,"bridge_url","http://bridge.example")
    monkeypatch.setattr(config.settings,"bridge_secret","fixture")
    monkeypatch.setattr(bridge,"transport",httpx.MockTransport(legacy_transport))
    asyncio.run(bridge.reset_client())
    def observation(amount):
        return {"data":[{"account_id":FIRST,"currency":"USD","name":"shared","ads":{"data":[{
            "id":"711114","name":"Test","status":"ACTIVE","effective_status":"ACTIVE",
            "campaign":{"id":"711112","name":"campaign"},"adset":{"id":"711113","name":"group"},
            "insights":{"data":[{"date_start":str(day),"date_stop":str(day),"spend":str(amount),"clicks":"2","impressions":"10","actions":[]}]}
        }]}}]}
    sync_sources=[]
    async def daily(account,first,last):
        assert first==last==day
        sync_sources.append(account)
        return observation(12)
    monkeypatch.setattr(fbtool,"_bridge_daily_stats",daily)
    try:
        apply()
        answer=client.get("/api/fb/accounts?all=true",headers=signed(BUYER))
        assert answer.status_code==200 and answer.json()["accounts"][0]["id"]==LEGACY and source_reads==["/accounts"]
        before=list(s.calls)
        sync=asyncio.run(fbtool.sync_stats(days=1))
        assert sync["accounts"]==1 and not sync["errors"] and sync_sources==[LEGACY] and s.calls==before
        bulka_stats.store(EXT,observation(17),day,day)
        assert db.one("SELECT account_id FROM fb_ads WHERE ad_id='711114'")["account_id"]==LEGACY
        assert db.one("SELECT spend FROM fb_stats WHERE ad_id='711114' AND day=?",(str(day),))["spend"]==12
        assert bulka_stats.report_data(EXT,day,day)[1][0]["spend"]==17
    finally:
        asyncio.run(bridge.reset_client())


@pytest.mark.parametrize("change", ["profile","cabinets"])
def test_live_identity_drift_blocks_confirm_but_never_touches_ads(stand,change):
    client,s=stand
    apply()
    p=plan(client,BUYER).json()
    if change=="profile":s.profiles[0]["account_id"]="799999"
    else:s.catalog.remove(SECOND)
    assert confirm(client,BUYER,p["plan_id"]).status_code==409 and not s.jobs and len(s.mutations)==1
    assert providers.bulka_external_id(LEGACY) is None


def test_same_owner_of_shared_cabinet_and_later_full_cutover(stand):
    client,s=stand
    db.exe("INSERT INTO fb_cabinets(account,ad_account,user_id,added_at) VALUES (?,?,?,?)",("888888",FIRST,BUYER["id"],db.now()))
    apply()
    assert details(client,BUYER)[FIRST]["can_launch"] and FIRST not in details(client,BUYER2)
    prepared=plan(client,BUYER).json()
    db.exe("INSERT INTO fb_bulka_bindings(account,external_id,meta_profile_id,bound_at) VALUES (?,?,?,?)",(LEGACY,EXT,META,db.now()))
    assert providers.bulka_account_id(EXT)==LEGACY and manual.aliases(EXT)=={}
    assert confirm(client,BUYER,prepared["plan_id"]).status_code==409 and not s.jobs
    assert details(client,BUYER)[FIRST]["can_release"]  # existing full binding keeps its established claim semantics


def test_cli_readonly_manifest_and_absent_target_show_specific_blocked(stand,tmp_path,capsys):
    _,s=stand
    path=tmp_path/"safe.json"
    path.write_text(json.dumps({**MANIFEST,"name":"same display name","source_profile_controls":{}}),encoding="utf-8")
    assert manual.main(["preflight","--manifest",str(path)])==0
    out=capsys.readouterr().out.splitlines()
    assert out[0].startswith("ВЕРДИКТ: OK") and out[1].startswith("NEXT:") and out[0]==out[-1]
    assert not db.q("SELECT * FROM fb_bulka_manual_cabinets")
    s.profiles=[]
    assert manual.main(["preflight","--manifest",str(path)])==2
    out=capsys.readouterr().out.splitlines()
    assert "Meta ID" in out[0] and out[0].startswith("ВЕРДИКТ: BLOCKED") and out[0]==out[-1]
    assert not db.q("SELECT * FROM fb_bulka_manual_cabinets")


def test_stdin_preflight_accepts_safe_projection_but_refuses_ambiguous_json(stand,monkeypatch,capsys):
    monkeypatch.setattr(sys,"stdin",io.StringIO(json.dumps(MANIFEST)))
    assert manual.main(["preflight","--manifest","-"])==0
    capsys.readouterr()
    duplicate=json.dumps(MANIFEST).removesuffix("}") + ',"meta_profile_id":"888888"}'
    monkeypatch.setattr(sys,"stdin",io.StringIO(duplicate))
    assert manual.main(["preflight","--manifest","-"])==2 and "повторяется" in capsys.readouterr().out
    assert not db.q("SELECT * FROM fb_bulka_manual_cabinets")
