import httpx
import pytest
from fastapi.testclient import TestClient

from app import access, actions, bot, bulka, cabinets, config, db
from tests.conftest import OWNER, run


@pytest.fixture
def ready(env, monkeypatch):
    monkeypatch.setattr(config.settings, "bulka_api_key", "test-bulka-key")
    access.touch_user(OWNER)
    cabinets.claim(OWNER["id"], "bulka:con_team", "801")
    db.exe("INSERT INTO fb_ads(ad_id,account_id,ad_account_id,name,status,effective_status) VALUES(?,?,?,?,?,?)",
           ("802", "bulka:con_team", "801", "QA", "PAUSED", "PAUSED"))
    return run(actions.plan_fb_status(access.scope_for(OWNER["id"]), "ad", "802", True))


def test_configured_active_does_not_imply_delivery_when_parent_is_paused(ready, monkeypatch):
    def handle(request):
        assert request.url.path.endswith("/set-status")
        return httpx.Response(200, json={"success": True, "unknown_outcome": False, "readback_status": "verified",
                                        "job_id": "job_status_fixture",
                                        "readback": {"id": "802", "connection_id": "con_team",
                                                     "account_id": "act_801", "level": "ads",
                                                     "status": "ACTIVE", "effective_status": "CAMPAIGN_PAUSED"}})

    monkeypatch.setattr(bulka, "transport", httpx.MockTransport(handle))
    result = run(actions.apply(ready["id"], OWNER["id"]))
    assert result["status"] == "applied"
    assert result["after"] == {"provider": "bulka", "job_id": "job_status_fixture",
                               "status": "ACTIVE", "effective_status": "CAMPAIGN_PAUSED"}
    assert db.one("SELECT status,effective_status FROM fb_ads WHERE ad_id='802'") == {
        "status": "ACTIVE", "effective_status": "CAMPAIGN_PAUSED"}


@pytest.mark.parametrize("reply", [
    {"success": False, "unknown_outcome": True, "job_id": "job_unconfirmed"},
    {"success": True, "unknown_outcome": False, "readback_status": "verified", "job_id": "job_unconfirmed",
     "readback": {"id": "999", "connection_id": "con_team", "account_id": "act_801", "level": "ads", "status": "ACTIVE"}},
])
def test_ambiguous_status_keeps_previous_cache_and_never_resends(ready, monkeypatch, reply):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200 if reply["success"] else 502, json=reply)

    monkeypatch.setattr(bulka, "transport", httpx.MockTransport(handle))
    result = run(actions.apply(ready["id"], OWNER["id"]))
    assert result["status"] == "requires_verification"
    assert result["after"]["job_id"] == "job_unconfirmed"
    assert db.one("SELECT effective_status FROM fb_ads WHERE ad_id='802'")["effective_status"] == "PAUSED"
    with pytest.raises(actions.ActionError):
        run(actions.apply(ready["id"], OWNER["id"]))
    assert len(requests) == 1


def test_documented_refusal_is_distinct_from_an_ambiguous_write(ready, monkeypatch):
    refused = {"type": "actions", "job_id": "job_refused", "success": False, "status": "failed",
               "unknown_outcome": False, "readback_status": "unconfirmed", "results": []}
    monkeypatch.setattr(bulka, "transport", httpx.MockTransport(lambda request: httpx.Response(502, json=refused)))
    result = run(actions.apply(ready["id"], OWNER["id"]))
    assert result["status"] == "failed" and "job_refused" in result["error"]
    assert db.one("SELECT effective_status FROM fb_ads WHERE ad_id='802'")["effective_status"] == "PAUSED"


def test_missing_effective_status_does_not_replace_the_last_measurement(ready, monkeypatch):
    response = {"job_id": "job_configured", "success": True, "unknown_outcome": False,
                "readback_status": "verified", "readback": {"id": "802", "connection_id": "con_team",
                                                           "account_id": "act_801", "level": "ads", "status": "ACTIVE"}}
    stamp = "2026-12-01T10:00:00Z"
    db.exe("UPDATE fb_ads SET updated_at=? WHERE ad_id='802'", (stamp,))
    monkeypatch.setattr(bulka, "transport", httpx.MockTransport(lambda request: httpx.Response(200, json=response)))
    result = run(actions.apply(ready["id"], OWNER["id"]))
    assert result["status"] == "applied" and result["after"]["effective_status"] is None
    assert db.one("SELECT status,effective_status,updated_at FROM fb_ads WHERE ad_id='802'") == {
        "status": "ACTIVE", "effective_status": "PAUSED", "updated_at": stamp}


@pytest.mark.parametrize("before", [None, "CAMPAIGN_PAUSED", "ADSET_PAUSED", "ACTIVE", "PAUSED"])
def test_cached_status_never_proves_the_configured_switch_before_a_bulka_write(ready, before):
    a = {**ready, "before": {"status": before}, "after": {"status": "ACTIVE"}}
    assert actions.can_restore_before(a) is False
    assert actions.can_restore_before({**a, "before": {"status": "PAUSED", "configured_verified": True}}) is False


@pytest.mark.parametrize("change", ["absent_readback_status","other_readback_status","with_readback","nonempty_results",
                                    "wrong_type","wrong_status","no_unknown_flag","invalid_job"])
def test_502_is_unknown_without_every_field_of_the_canonical_refusal(ready, monkeypatch, change):
    refused = {"type":"actions","job_id":"job_refused","success":False,"status":"failed","unknown_outcome":False,
               "readback_status":"unconfirmed","results":[]}
    if change=="absent_readback_status": del refused["readback_status"]
    elif change=="other_readback_status": refused["readback_status"]="verified"
    elif change=="with_readback": refused["readback"]=None
    elif change=="nonempty_results": refused["results"]=[{"status":"failed"}]
    elif change=="wrong_type": refused["type"]="launch"
    elif change=="wrong_status": refused["status"]="queued"
    elif change=="no_unknown_flag": del refused["unknown_outcome"]
    else: refused["job_id"]="job_bad value&test-token"
    monkeypatch.setattr(bulka,"transport",httpx.MockTransport(lambda r:httpx.Response(502,json=refused)))
    result=run(actions.apply(ready["id"],OWNER["id"]))
    assert result["status"]=="requires_verification" and "Исход неизвестен, сверьте квитанцию." in result["error"]
    assert ("job_refused" in result["error"]) == (change!="invalid_job")
    assert "test-token" not in result["error"] and "повтор" not in result["error"].lower()


@pytest.mark.parametrize("effective, label", [("CAMPAIGN_PAUSED","кампания на паузе"),
                                             ("ADSET_PAUSED","группа объявлений на паузе"),(None,"неизвестен")])
def test_after_receipt_card_separates_configured_effective_and_job(ready,monkeypatch,effective,label):
    read={"id":"802","connection_id":"con_team","account_id":"act_801","level":"ads","status":"ACTIVE"}
    if effective: read["effective_status"]=effective
    reply={"job_id":"job_status","success":True,"unknown_outcome":False,"readback_status":"verified","readback":read}
    requests=[]
    def handle(req):
        requests.append(req);return httpx.Response(200,json=reply)
    monkeypatch.setattr(bulka,"transport",httpx.MockTransport(handle))
    result=run(actions.apply(ready["id"],OWNER["id"]))
    card=run(actions.describe(result))
    assert not card["can_rollback"] and "Переключатель · включён (ACTIVE)" in card["lines"]
    observed=next(s for s in card["lines"] if s.startswith("Фактический статус"))
    assert label in observed and "ACTIVE" not in observed and any("job_status" in s for s in card["lines"])
    with pytest.raises(actions.ActionError,match="исходное положение"):
        run(actions.rollback(ready["id"],OWNER["id"]))
    assert len(requests)==1 and not db.q("SELECT id FROM actions WHERE rollback_of=?",(ready["id"],))


@pytest.mark.parametrize("reply", [{"success":True,"requestsLeft":0},{"success":True,"requestsLeft":43}])
def test_plain_confirmation_is_terminal_without_inventing_a_measurement(ready,env,monkeypatch,reply):
    from app.main import app
    actor=OWNER["id"]
    headers={"X-Init-Data":access.sign_init_data(OWNER,config.settings.bot_token)}
    before="2026-10-01T10:00:00Z"
    db.exe("UPDATE fb_ads SET status='PAUSED',effective_status='CAMPAIGN_PAUSED',updated_at=? WHERE ad_id='802'",(before,))
    db.exe("INSERT INTO fb_bulka_metrics(profile,ad_id,day,cabinet,ad,metrics,updated_at) VALUES(?,?,?,?,?,?,?)",
           ("con_team","802","2026-10-01","801",db.jdump({"status":"PAUSED","effective_status":"CAMPAIGN_PAUSED"}),
            db.jdump({"day":"2026-10-01"}),before))
    initial=[db.q("SELECT * FROM "+name) for name in ("fb_ads","fb_bulka_metrics","fb_stats")]
    calls=[]
    def handle(req):
        calls.append(req);return httpx.Response(200,json=reply)
    monkeypatch.setattr(bulka,"transport",httpx.MockTransport(handle))
    with TestClient(app) as client:
        route="/api/actions/"+ready["id"]
        response=client.post(route+"/apply",headers=headers)
        assert response.status_code==200
        card=response.json()
        assert card["status"]=="accepted" and card["status_label"]=="Принято Булкой" and not card["can_rollback"]
        assert card["lines"]==["Булка приняла команду включения.","Фактический статус в этом ответе не измерялся."]
        assert client.post(route+"/apply",headers=headers).status_code==400
        undo=client.post(route+"/rollback",headers=headers)
        assert undo.status_code==400 and "исходное положение" in undo.json()["error"]
        assert next(a for a in client.get("/api/actions",headers=headers).json()["actions"] if a["id"]==ready["id"])["lines"]==card["lines"]
    assert actions.get(ready["id"])["after"]=={"provider":"bulka","outcome":"accepted","requested_action":"start"}
    assert len(calls)==1 and all(db.q("SELECT * FROM "+name)==old for name,old in zip(("fb_ads","fb_bulka_metrics","fb_stats"),initial))
    db.exe("INSERT INTO msg_links(chat_id,message_id,text,meta,user_id) VALUES(?,?,?,?,?)",
           (actor,77,"QA",db.jdump({"actions":[ready["id"]],"private":True}),actor))
    run(bot.render(actor,77))
    message=[c for c in env.tg.calls if c.get("method")=="editMessageText"][-1]
    assert "Принято Булкой" in message["text"] and "Фактический статус в этом ответе не измерялся." in message["text"]
    assert "ACTIVE" not in message["text"] and "Откатить" not in str(message["reply_markup"])


@pytest.mark.parametrize("reply", [{"success":True},{"success":True,"message":"","requestsLeft":43},
                                   {"success":True,"job_id":"job_bad"},{"success":True,"readback":None},
                                   {"success":True,"unknown_outcome":False},{"success":True,"effective_status":"ACTIVE"},
                                   {"success":True,"requestsLeft":True},{"success":"true"},{"success":True,"message":{"raw":"secret"}}])
def test_malformed_receipt_never_downgrades_to_plain_acceptance(ready,monkeypatch,reply):
    monkeypatch.setattr(bulka,"transport",httpx.MockTransport(lambda r:httpx.Response(200,json=reply)))
    result=run(actions.apply(ready["id"],OWNER["id"]))
    assert result["status"]=="requires_verification" and actions.verification_message(result)==result["error"]
    assert db.one("SELECT effective_status FROM fb_ads WHERE ad_id='802'")["effective_status"]=="PAUSED"


def test_plain_refusal_is_known_and_preserves_every_cache(ready,monkeypatch):
    calls=[]
    def response(req):
        calls.append(req);return httpx.Response(200,json={"success":False,"message":"fixture-private","requestsLeft":16})
    monkeypatch.setattr(bulka,"transport",httpx.MockTransport(response))
    before=db.q("SELECT * FROM fb_ads")
    result=run(actions.apply(ready["id"],OWNER["id"]))
    assert result["status"]=="failed" and "fixture-private" not in result["error"]
    assert db.q("SELECT * FROM fb_ads")==before and len(calls)==1
