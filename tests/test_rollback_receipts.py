import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from app import access, actions, bot, bulka, cabinets, config, db, fbtool, keitaro
from tests.conftest import BUYER, OWNER, BUYER2, run


def headers(user):
    return {"X-Init-Data":access.sign_init_data(user,config.settings.bot_token)}


def original_campaign():
    access.touch_user(OWNER)
    action=run(actions.plan_campaign_state(access.scope_for(OWNER["id"]),2,False))
    return run(actions.apply(action["id"],OWNER["id"]))


def historical_bulka_inverse(status):
    access.touch_user(OWNER)
    scope=access.scope_for(OWNER["id"])
    cabinets.claim(OWNER["id"],"bulka:con_team","801")
    db.exe("INSERT INTO fb_ads(ad_id,account_id,ad_account_id,name,status,effective_status) VALUES(?,?,?,?,?,?)",
           ("802","bulka:con_team","801","QA","ACTIVE","CAMPAIGN_PAUSED"))
    original=run(actions.plan_fb_status(scope,"ad","802",True))
    original.update(status="applied",before={"status":"PAUSED"},applied_at=db.now(),
                    after={"provider":"bulka","job_id":"job_first","status":"ACTIVE","effective_status":"CAMPAIGN_PAUSED"})
    # Older rows stored the statistical state under 'status' before the provider returned a receipt.
    db.exe("UPDATE actions SET before=? WHERE id=?",(db.jdump(original["before"]),original["id"]))
    original=actions._save(original)
    inv=actions._inverse_action(original,OWNER["id"])
    inv.update(status=status,after={"provider":"bulka","job_id":"job_historical"},
               error="HTTP 502, повторите позже. fixture-private")
    return original, actions._save(inv)


def test_parallel_rollback_reserves_one_inverse_and_replays_its_receipt(env,monkeypatch):
    original=original_campaign()
    writes=[]
    send=keitaro.set_campaign_state
    async def exercise():
        entered,release=asyncio.Event(),asyncio.Event()
        async def hold(*args):
            writes.append(args);entered.set(); await asyncio.wait_for(release.wait(),3);return await send(*args)
        monkeypatch.setattr(keitaro,"set_campaign_state",hold)
        first=asyncio.create_task(actions.rollback(original["id"],OWNER["id"]))
        try:
            await asyncio.wait_for(entered.wait(),3)
            other=await actions.rollback(original["id"],OWNER["id"])
            assert other["status"]=="applying" and other["rollback_of"]==original["id"]
        finally:
            release.set()
        done=await first
        assert done["id"]==other["id"] and done["status"]=="applied"
        assert (await actions.rollback(original["id"],OWNER["id"]))["id"]==done["id"]
    run(exercise())
    assert len(writes)==1 and len(db.q("SELECT id FROM actions WHERE rollback_of=?",(original["id"],)))==1
    assert actions.get(original["id"])["status"]=="rolled_back"


def test_unknown_inverse_does_not_make_another_request(env,monkeypatch):
    original=original_campaign()
    posted=[]
    async def lost(*args):
        posted.append(args);raise bulka.BulkaUnknownOutcome("502: retry later",job_id="job_unknown")
    monkeypatch.setattr(keitaro,"set_campaign_state",lost)
    first=run(actions.rollback(original["id"],OWNER["id"]))
    assert first["status"]=="requires_verification" and first["after"]["job_id"]=="job_unknown"
    db.set_setting("write_enabled","0")
    repeat=run(actions.rollback(original["id"],OWNER["id"]))
    assert repeat["id"]==first["id"] and len(posted)==1
    described=run(actions.describe(actions.get(original["id"])))
    assert described["has_rollback_receipt"] and not described["can_rollback"]
    assert run(actions.rollback_receipt(original["id"],OWNER["id"]))["id"]==first["id"]


def test_historical_bulka_inverse_only_discloses_its_protected_receipt(env,monkeypatch):
    from app.main import app
    original,inv=historical_bulka_inverse("requires_verification")
    monkeypatch.setattr(bulka,"transport",httpx.MockTransport(lambda r:pytest.fail("historical receipt sent a request")))
    access.touch_user(BUYER)
    access.set_role(BUYER["id"],"buyer",[0],OWNER["id"])
    with TestClient(app) as client:
        repeated=client.post("/api/actions/"+original["id"]+"/rollback",headers=headers(OWNER))
        assert repeated.status_code==200 and repeated.json()["id"]==inv["id"]
        assert repeated.json()["error"]=="Исход неизвестен, сверьте квитанцию. Задание job_historical."
        assert "fixture-private" not in repeated.text and "повторите" not in repeated.text.lower()
        for verb,path in (("get","/rollback-receipt"),("post","/rollback")):
            denied=getattr(client,verb)("/api/actions/"+original["id"]+path,headers=headers(BUYER))
            assert denied.status_code in {400,403} and "job_historical" not in denied.text
        assert "job_historical" not in client.get("/api/actions",headers=headers(BUYER)).text
        db.exe("DELETE FROM fb_cabinets WHERE account=? AND ad_account=?",("bulka:con_team","801"))
        lost=client.get("/api/actions/"+original["id"]+"/rollback-receipt",headers=headers(OWNER))
        assert lost.status_code==403 and "job_historical" not in lost.text
    assert len(db.q("SELECT id FROM actions WHERE rollback_of=?",(original["id"],)))==1


def test_historical_pending_bulka_inverse_cannot_be_applied_or_approved(env,monkeypatch):
    original,inv=historical_bulka_inverse("pending")
    monkeypatch.setattr(bulka,"transport",httpx.MockTransport(lambda r:pytest.fail("old inverse sent a write")))
    assert run(actions.rollback(original["id"],OWNER["id"]))["id"]==inv["id"]
    assert not run(actions.describe(inv))["can_apply"]
    with pytest.raises(actions.ActionError,match="исходное положение"):
        run(actions.apply(inv["id"],OWNER["id"]))
    with pytest.raises(actions.ActionError,match="исходное положение"):
        actions.mark(inv["id"],"approved",OWNER["id"])


def test_telegram_card_and_undo_callback_use_verified_receipt_messages(env):
    original,inv=historical_bulka_inverse("requires_verification")
    owner=OWNER["id"]
    db.exe("INSERT INTO msg_links(chat_id,message_id,text,meta,user_id) VALUES(?,?,?,?,?)",
           (owner,51,"QA",db.jdump({"actions":[original["id"],inv["id"]],"private":True}),owner))
    run(bot.render(owner,51))
    msg=[c for c in env.tg.calls if c.get("method")=="editMessageText"][-1]
    assert "включён (ACTIVE)" in msg["text"] and "кампания на паузе (CAMPAIGN_PAUSED)" in msg["text"]
    assert "Исход неизвестен, сверьте квитанцию. Задание job_historical." in msg["text"]
    assert "повторите позже" not in msg["text"].lower() and "не удался" not in msg["text"].lower()
    buttons=[i["text"] for r in msg["reply_markup"]["inline_keyboard"] for i in r]
    assert any("Квитанция отката" in i for i in buttons) and not any("Откатить" in i for i in buttons)
    run(bot._action_button({"id":"qa"},original["id"],"undo",owner,owner,51))
    answer=[c for c in env.tg.calls if c.get("method")=="answerCallbackQuery"][-1]
    assert answer["text"]=="Исход неизвестен, сверьте квитанцию. Задание job_historical." and answer["show_alert"]


@pytest.mark.parametrize("entry", ["http", "telegram", "shared"])
@pytest.mark.parametrize("state", ["authorized", "revoked"])
def test_cancelling_historical_inverse_requires_current_source_cabinet(env, monkeypatch, entry, state):
    from app.main import app
    from tests.test_flows import cb

    for user in (BUYER, BUYER2):
        access.touch_user(user)
        access.set_role(user["id"], "buyer", [4], OWNER["id"])
    async def current_group(*args):
        return 4
    monkeypatch.setattr(fbtool, "group_for_entity", current_group)
    monkeypatch.setattr(bulka, "transport", httpx.MockTransport(lambda request: pytest.fail("cancellation contacted Bulka")))
    cabinets.claim(BUYER["id"], "bulka:con_cancel", "731")
    db.exe("INSERT INTO fb_ads(ad_id,account_id,ad_account_id,name,status,effective_status) VALUES(?,?,?,?,?,?)",
           ("732","bulka:con_cancel","731","private-cabinet-label","ACTIVE","CAMPAIGN_PAUSED"))
    original=run(actions.plan_fb_status(access.scope_for(BUYER["id"]), "ad", "732", True))
    original.update(status="applied", applied_at=db.now(),
                    after={"provider":"bulka", "job_id":"job_source_private", "status":"ACTIVE", "effective_status":"CAMPAIGN_PAUSED"})
    original=actions._save(original)
    inverse=actions._save(actions._inverse_action(original, BUYER["id"]))
    if state=="revoked":
        db.exe("UPDATE fb_cabinets SET user_id=? WHERE account=? AND ad_account=?",
               (BUYER2["id"], "bulka:con_cancel", "731"))
    before=db.q("SELECT * FROM actions ORDER BY id")
    before_audit=db.q("SELECT * FROM audit ORDER BY id")
    if entry=="http":
        with TestClient(app) as client:
            response=client.post("/api/actions/"+inverse["id"]+"/cancel", headers=headers(BUYER))
        assert response.status_code==(200 if state=="authorized" else 403)
        if state=="revoked":
            assert response.json()=={"error":"Нет действующего доступа к исходному объекту."}
            assert "private" not in response.text and inverse["id"] not in response.text
    elif entry=="telegram":
        run(bot.handle_update(cb("a:"+inverse["id"]+":no", BUYER, 73)))
        callback=[c for c in env.tg.calls if c.get("method")=="answerCallbackQuery"][-1]
        assert callback["text"]==("Отменено" if state=="authorized" else "Нет действующего доступа к исходному объекту.")
        if state=="revoked":
            assert callback["show_alert"] and not any(c.get("method")=="editMessageText" for c in env.tg.calls)
    elif state=="authorized":
        assert actions.mark(inverse["id"],"cancelled",BUYER["id"])["status"]=="cancelled"
    else:
        with pytest.raises(actions.RollbackAccessDenied):
            actions.mark(inverse["id"],"cancelled",BUYER["id"])
    if state=="revoked":
        assert db.q("SELECT * FROM actions ORDER BY id")==before and db.q("SELECT * FROM audit ORDER BY id")==before_audit
    else:
        assert actions.get(inverse["id"])["status"]=="cancelled" and actions.get(original["id"])["status"]=="applied"


@pytest.mark.parametrize("entry", ["http", "telegram"])
def test_source_access_revoked_after_async_cancel_check_is_rechecked_in_write_transaction(env,monkeypatch,entry):
    from app.main import app
    from tests.test_flows import cb

    original, inverse=historical_bulka_inverse("pending")
    old=actions._rollback_access
    async def revoke_after_successful_check(a, uid):
        await old(a,uid)
        db.exe("DELETE FROM fb_cabinets WHERE account=? AND ad_account=?", ("bulka:con_team","801"))
    monkeypatch.setattr(actions,"_rollback_access",revoke_after_successful_check)
    real_cabinet=actions._fb_cabinet_checked
    observed=[]
    def observe(*args,**kwargs):
        observed.append(db.conn().in_transaction)
        return real_cabinet(*args,**kwargs)
    monkeypatch.setattr(actions,"_fb_cabinet_checked",observe)
    before=db.q("SELECT * FROM actions ORDER BY id")
    if entry=="http":
        with TestClient(app) as client:
            r=client.post("/api/actions/"+inverse["id"]+"/cancel",headers=headers(OWNER))
        assert r.status_code==403 and "job_historical" not in r.text
    else:
        run(bot.handle_update(cb("a:"+inverse["id"]+":no",OWNER,73)))
        denied=[c for c in env.tg.calls if c.get("method")=="answerCallbackQuery"][-1]
        assert denied["show_alert"] and "доступа" in denied["text"]
    assert observed[-1] is True and db.q("SELECT * FROM actions ORDER BY id")==before


@pytest.mark.parametrize("entry", ["http_read", "tg_receipt", "http_repeat", "tg_undo"])
def test_reading_after_transfer_does_not_identify_new_owner_or_cabinet(env,monkeypatch,entry):
    from app.main import app
    from tests.test_flows import cb

    original,inverse=historical_bulka_inverse("requires_verification")
    for user in (BUYER,{**BUYER2,"first_name":"СкрытыйВладелец","username":"other_private_owner"}):
        access.touch_user(user)
        access.set_role(user["id"],"buyer",[4],OWNER["id"])
    db.exe("UPDATE actions SET created_by=?,group_id=4 WHERE id IN (?,?)",(BUYER["id"],original["id"],inverse["id"]))
    db.exe("UPDATE fb_cabinets SET user_id=? WHERE account=? AND ad_account=?",(BUYER["id"],"bulka:con_team","801"))
    async def group(*args):return 4
    monkeypatch.setattr(fbtool,"group_for_entity",group)
    assert run(actions.rollback_receipt(original["id"],BUYER["id"]))["id"]==inverse["id"]
    db.exe("UPDATE fb_cabinets SET user_id=? WHERE account=? AND ad_account=?",(BUYER2["id"],"bulka:con_team","801"))
    before=db.q("SELECT * FROM actions ORDER BY id")
    if entry.startswith("http_"):
        with TestClient(app) as client:
            path="/api/actions/"+original["id"]
            result=(client.get(path+"/rollback-receipt",headers=headers(BUYER)) if entry=="http_read"
                    else client.post(path+"/rollback",headers=headers(BUYER)))
        assert result.status_code==403
        text=result.json()["error"]
    else:
        op="receipt" if entry=="tg_receipt" else "undo"
        run(bot.handle_update(cb("a:"+original["id"]+":"+op,BUYER,74)))
        result=[c for c in env.tg.calls if c.get("method")=="answerCallbackQuery"][-1]
        assert result["show_alert"] and not any(c.get("method")=="editMessageText" for c in env.tg.calls)
        text=result["text"]
    assert text=="Нет действующего доступа к исходному объекту."
    for private in ("СкрытыйВладелец","other_private_owner",str(BUYER2["id"]),"801","802","job_historical"):
        assert private not in text
    assert db.q("SELECT * FROM actions ORDER BY id")==before
