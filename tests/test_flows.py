import json

from fastapi.testclient import TestClient

from app import access, actions, agent, bot, cabinets, config, db, fbtool, scheduler, telegram
from tests.conftest import BUYER, OWNER, BUYER2, run
from tests.fakes import tool_call

GROUP = -1001000000001


def users():
    access.touch_user(OWNER)
    access.touch_user(BUYER)
    access.set_role(BUYER["id"], "buyer", [4], OWNER["id"])


def group_msg(text, frm=BUYER, mid=10, reply_to=None):
    m = {"message_id": mid, "chat": {"id": GROUP, "type": "supergroup"}, "from": frm, "text": text}
    if reply_to:
        m["reply_to_message"] = reply_to
    return {"update_id": 1, "message": m}


def cb(data, frm=BUYER, mid=1001):
    return {"update_id": 2, "callback_query": {"id": "q1", "from": frm, "data": data,
                                               "message": {"message_id": mid, "chat": {"id": GROUP}}}}


def test_agent_uses_tools_and_answers(env):
    users()
    env.ai.script = [
        lambda m: tool_call("get_report", {"dimensions": ["placement"], "period": "10d", "sort_by": "sales"}),
        lambda m: {"content": _answer_from_report(m)},
    ]
    ans = run(agent.ask(access.scope_for(BUYER["id"]), access.get_user(BUYER["id"]),
                        "какой плейсмент лучший за 10 дней?"))
    assert not ans.error and ans.reports and "IG Reels" in ans.text
    sys_prompt = env.ai.requests[0]["messages"][0]["content"]
    assert "Зона доступа: кампании групп: TEAM_A" in sys_prompt and "{{placement}}" in sys_prompt
    assert env.ai.requests[0]["model"] == "gpt-4o-mini"


def _answer_from_report(messages):
    tool = json.loads([m for m in messages if m["role"] == "tool"][-1]["content"])
    top = tool["rows"][0]
    return f"За 10 дней лучший <b>{top['placement']}</b>: {top['sales']} продаж, CR {str(top['cr']).replace('.', ',')}%."


def test_invented_numbers_trigger_repair(env):
    users()
    env.ai.script = [
        lambda m: tool_call("get_report", {"dimensions": ["placement"], "period": "7d"}),
        lambda m: {"content": "Лучший IG Reels: 98 765 продаж."},
        lambda m: {"content": "Лучший IG Reels, цифры в отчёте."},
    ]
    ans = run(agent.ask(access.scope_for(BUYER["id"]), access.get_user(BUYER["id"]), "лучший плейсмент?"))
    assert "98 765" not in ans.text
    repair = env.ai.requests[2]["messages"][-1]["content"]
    assert "98 765" in repair


def test_fallback_on_refusal(env):
    users()
    env.ai.script = [lambda m: {"content": "I can't help with that."}, lambda m: {"content": "Вот ответ."}]
    ans = run(agent.ask(access.scope_for(BUYER["id"]), access.get_user(BUYER["id"]), "вопрос"))
    assert ans.text == "Вот ответ." and env.ai.requests[1]["model"] == config.settings.llm_fallback_model


def test_group_question_with_action_and_buttons(env):
    users()
    env.ai.script = [
        lambda m: tool_call("compare_offers", {"campaign_id": 2, "period": "7d"}),
        lambda m: tool_call("propose_offer_split", {"stream_id": 5, "changes": [{"offer_id": 419, "share": 100}],
                                                    "reason": "лучший CR"}, "c2"),
        lambda m: {"content": "Предлагаю отдать весь трафик потока «Основа» офферу FitTrack Pro A."},
    ]
    run(bot.handle_update(group_msg("@demo_pilot_bot выключи слабые офферы в FitTrack")))
    sends = [c for c in env.tg.calls if c["method"] == "sendMessage"]
    assert sends[0]["text"].startswith("⏳")
    final = [c for c in env.tg.calls if c["method"] == "editMessageText"][-1]
    assert "Изменение:" in final["text"] and "40% → 100%" in final["text"]
    buttons = [b for row in final["reply_markup"]["inline_keyboard"] for b in row]
    aid = next(b["callback_data"].split(":")[1] for b in buttons if b.get("callback_data", "").endswith(":ok"))
    assert any("url" in b for b in buttons)                               # open-in-app link
    mid = final["message_id"]
    # someone else cannot apply
    access.touch_user(BUYER2)
    access.set_role(BUYER2["id"], "buyer", [5], OWNER["id"])
    run(bot.handle_update(cb(f"a:{aid}:ok", BUYER2, mid)))
    assert any(c["method"] == "answerCallbackQuery" and c.get("show_alert") for c in env.tg.calls)
    assert not env.kt.puts
    # the author: ok -> yes
    run(bot.handle_update(cb(f"a:{aid}:ok", BUYER, mid)))
    kb = [c for c in env.tg.calls if c["method"] == "editMessageText"][-1]["reply_markup"]["inline_keyboard"]
    assert any(b["callback_data"] == f"a:{aid}:yes" for row in kb for b in row if "callback_data" in b)
    run(bot.handle_update(cb(f"a:{aid}:yes", BUYER, mid)))
    assert env.kt.puts and actions.get(aid)["status"] == "applied"
    last = [c for c in env.tg.calls if c["method"] == "editMessageText"][-1]
    assert "применено" in last["text"] and "Тимур" in last["text"]
    run(bot.handle_update(cb(f"a:{aid}:undo", BUYER, mid)))
    assert actions.get(aid)["status"] == "rolled_back"


def test_reply_continues_conversation(env):
    users()
    env.ai.script = [lambda m: {"content": "Первый ответ."}]
    run(bot.handle_update(group_msg("@demo_pilot_bot привет")))
    first = [c for c in env.tg.calls if c["method"] == "editMessageText"][-1]
    env.ai.script = [lambda m: {"content": f"Помню: {len([x for x in m if x['role'] == 'user'])} вопроса."}]
    reply = {"message_id": first["message_id"], "from": {"id": 9000000001, "is_bot": True}, "text": "Первый ответ."}
    run(bot.handle_update(group_msg("а подробнее?", mid=11, reply_to=reply)))
    last = [c for c in env.tg.calls if c["method"] == "editMessageText"][-1]
    assert "Помню: 2 вопроса" in last["text"]


def test_ignores_unaddressed_and_other_chats(env):
    users()
    run(bot.handle_update(group_msg("просто болтаем")))
    other = group_msg("@demo_pilot_bot эй")
    other["message"]["chat"]["id"] = -100999
    run(bot.handle_update(other))
    assert not env.tg.calls and not env.ai.requests


def test_pending_user_requests_access_and_owner_assigns(env):
    users()
    stranger = {"id": 7777, "first_name": "Новичок"}
    run(bot.handle_update(group_msg("@demo_pilot_bot сколько лидов?", frm=stranger)))
    req = [c for c in env.tg.calls if c["method"] == "sendMessage" and "просит доступ" in c["text"]]
    assert req and req[0]["chat_id"] == OWNER["id"] and not env.ai.requests      # request goes to the owner's DM
    kb = req[0]["reply_markup"]["inline_keyboard"]
    pick = next(b["callback_data"] for row in kb for b in row if b["callback_data"].startswith("gp:7777:buyer"))
    run(bot.handle_update(cb(pick, BUYER)))            # a buyer cannot open the picker
    assert not [c for c in env.tg.calls if c["method"] == "editMessageReplyMarkup"]
    run(bot.handle_update(cb(pick, OWNER)))
    picker = [c for c in env.tg.calls if c["method"] == "editMessageReplyMarkup"][-1]["reply_markup"]["inline_keyboard"]
    btn = next(b["callback_data"] for row in picker for b in row if b["callback_data"] == "r:7777:buyer:4")
    run(bot.handle_update(cb(btn, BUYER)))              # a buyer cannot assign roles
    assert access.get_user(7777)["role"] == "pending"
    run(bot.handle_update(cb(btn, OWNER)))
    assert access.get_user(7777)["role"] == "buyer" and access.get_user(7777)["groups"] == [4]
    told = [c for c in env.tg.calls if c["method"] == "sendMessage" and c["chat_id"] == 7777]
    assert told and "Доступ к KT Pilot" in told[-1]["text"]


def test_group_picker_pages_and_suggestions(env):
    users()
    env.kt.groups += [{"id": 100 + i, "name": f"G{i:02d}", "position": 0, "type": "campaigns"} for i in range(30)]
    env.kt.groups.append({"id": 200, "name": "BUYER3", "position": 0, "type": "campaigns"})
    evg = {"id": 8888, "first_name": "Buyer3", "username": "buyer3_dev"}
    run(bot.handle_update(group_msg("@demo_pilot_bot привет", frm=evg)))
    req = [c for c in env.tg.calls if c["method"] == "sendMessage" and "просит доступ" in c["text"]][-1]
    labels = [b["text"] for row in req["reply_markup"]["inline_keyboard"] for b in row]
    assert "Баер BUYER3" in labels                                            # suggested by name
    run(bot.handle_update(cb("gp:8888:buyer:0", OWNER)))
    kb = [c for c in env.tg.calls if c["method"] == "editMessageReplyMarkup"][-1]["reply_markup"]["inline_keyboard"]
    names = [b["text"] for row in kb for b in row]
    assert "▶" in names and "1 из 2" in names and len([n for n in names if n.startswith("G")]) <= bot.PAGE
    run(bot.handle_update(cb("gp:8888:buyer:1", OWNER)))
    kb2 = [c for c in env.tg.calls if c["method"] == "editMessageReplyMarkup"][-1]["reply_markup"]["inline_keyboard"]
    assert "◀" in [b["text"] for row in kb2 for b in row]


def test_bot_added_to_group_by_owner(env):
    users()
    db.set_setting("group_chat_id", "0")          # no team group yet (the new-team case)
    assert db.group_chat_id() == 0
    upd = lambda frm, status, cid=-100777: {"update_id": 9, "my_chat_member": {
        "chat": {"id": cid, "type": "supergroup", "title": "TEAM_B team"}, "from": frm,
        "new_chat_member": {"status": status, "user": {"id": 9000000001, "is_bot": True}}}}
    run(bot.handle_update(upd(BUYER, "member")))
    assert db.group_chat_id() == 0                                         # only an owner can connect a group
    run(bot.handle_update(upd(OWNER, "member")))
    assert db.group_chat_id() == -100777
    hello = [c for c in env.tg.calls if c["method"] == "sendMessage" and c["chat_id"] == -100777][-1]
    assert "KT Pilot" in hello["text"] and "администратором" in hello["text"]
    run(bot.handle_update(upd(OWNER, "left")))
    assert db.group_chat_id() == 0


def test_works_without_group(env):
    users()
    db.set_setting("group_chat_id", "0")
    run(scheduler.send_digest())
    run(scheduler.run_alerts())
    sent = [c for c in env.tg.calls if c['method'] == 'sendMessage']
    assert sent and all(c['chat_id'] > 0 for c in sent)   # private notices do not need a connected group
    stranger = {"id": 9191, "first_name": "Новый"}
    run(bot.handle_update({"update_id": 3, "message": {"message_id": 5, "chat": {"id": 9191, "type": "private"},
                                                        "from": stranger, "text": "/start"}}))
    assert [c for c in env.tg.calls if c["method"] == "sendMessage" and c["chat_id"] == OWNER["id"]]


def test_fb_tools_hidden_without_fbtool(env):
    from app import tools
    names = {t["function"]["name"] for t in tools.tool_list()}
    assert "fb_report" in names
    config.settings.fbtool_key = ""
    names = {t["function"]["name"] for t in tools.tool_list()}
    assert "fb_report" not in names and "propose_fb_status" not in names and "get_report" in names
    assert "/fb" not in bot.help_text()


def test_commands(env):
    users()
    run(bot.handle_update(group_msg("/digest@demo_pilot_bot")))
    t = [c for c in env.tg.calls if c["method"] == "sendMessage"][-1]["text"]
    assert "Сводка за" in t and "Лиды" in t and "\u2014" not in t
    run(bot.handle_update(group_msg("/top")))
    t = [c for c in env.tg.calls if c["method"] == "sendMessage"][-1]["text"]
    assert "Лучшие" in t


def test_clarify_buttons(env):
    users()
    env.ai.script = [lambda m: tool_call("ask_user", {"question": "Какую кампанию?", "options": ["FitTrack", "CloudVPN"]}),
                     lambda m: {"content": "Беру FitTrack."}]
    run(bot.handle_update(group_msg("@demo_pilot_bot поменяй доли")))
    msg = [c for c in env.tg.calls if c["method"] == "editMessageText"][-1]
    btn = next(b for row in msg["reply_markup"]["inline_keyboard"] for b in row if b.get("text") == "FitTrack")
    run(bot.handle_update(cb(btn["callback_data"], BUYER, msg["message_id"])))
    assert "FitTrack" in env.ai.requests[-1]["messages"][-1]["content"]


def test_api_flow(env):
    users()
    from app.main import app
    token = config.settings.bot_token
    h = {"X-Init-Data": access.sign_init_data(BUYER, token)}
    with TestClient(app) as c:
        assert c.get("/api/me").status_code == 401
        me = c.get("/api/me", headers=h).json()
        assert me["user"]["role"] == "buyer" and me["groups"] == [{"id": 4, "name": "TEAM_A", "owner": False}]
        s = c.get("/api/summary?period=7d", headers=h).json()
        assert s["current"]["clicks"] > 0 and s["series"]
        rep = c.post("/api/report", json={"dims": ["placement"], "period": "10d"}, headers=h).json()
        assert rep["rows"][0]["placement_label"] in ("IG Reels", "FB Лента (моб.)")
        exp = c.post("/api/export", json={"dims": ["placement"], "period": "7d"}, headers=h).json()
        assert c.get(exp["url"].replace(config.settings.public_url, "")).content.startswith("﻿".encode())
        camp = c.get("/api/campaign/2", headers=h).json()
        assert camp["campaign"]["buyer"] == "TEAM_A"
        assert c.get("/api/campaign/99", headers=h).status_code == 404
        plan = c.post("/api/plan/offers", json={"stream_id": 5, "changes": [{"offer_id": 458, "enabled": False}]},
                      headers=h).json()
        res = c.post(f"/api/actions/{plan['id']}/apply", headers=h).json()
        assert res["status"] == "applied"
        assert c.get("/api/team", headers=h).status_code == 403
        oh = {"X-Init-Data": access.sign_init_data(OWNER, token)}
        team = c.get("/api/team", headers=oh).json()
        assert {u["id"] for u in team["users"]} >= {BUYER["id"], OWNER["id"]}
        st = c.post("/api/settings", json={"write_enabled": "0", "bogus": 1}, headers=oh).json()
        assert st["settings"]["write_enabled"] == "0"
        env.ai.script = [lambda m: {"content": "Ответ из приложения."}]
        job = c.post("/api/ask", json={"text": "привет"}, headers=h).json()
        import time
        for _ in range(50):
            j = c.get(f"/api/ask/{job['job_id']}", headers=h).json()
            if j["status"] != "running":
                break
            time.sleep(0.05)
        assert j["status"] == "done" and "Ответ из приложения" in j["answer"]["html"]


def test_webhook_secret(env):
    from app.main import app
    with TestClient(app) as c:
        assert c.post("/tg/wrong", json={}).status_code == 403
        r = c.post("/tg/whsecret", json={"update_id": 1}, headers={"X-Telegram-Bot-Api-Secret-Token": "whsecret"})
        assert r.status_code == 200


def test_fbtool_sync_and_report(env):
    users()
    changes = run(fbtool.sync_accounts())
    assert changes == [] and len(fbtool.active_accounts()) == 1
    raw = db.q("SELECT * FROM fb_accounts")
    assert all("SECRET" not in json.dumps(r) for r in raw)
    res = run(fbtool.sync_stats(days=2))
    assert res["accounts"] == 1 and fbtool.quota()["left"] == 98
    ad = db.one("SELECT * FROM fb_ads WHERE ad_id='111'")
    assert ad["buyer_tag"] == "acc2" and ad["pixel"] == "832355259422470"
    rep = run(fbtool.report(access.scope_for(BUYER["id"]), "7d", "ad"))
    row = next(r for r in rep["rows"] if r["id"] == "111")
    assert row["spend"] == 90.5 and row["tracker_clicks"] > 0 and row["link_clicks"] == 1450
    svt = run(fbtool.report(access.scope_for(BUYER2["id"]) if access.get_user(BUYER2["id"]) else access.Scope(5002, "buyer", {5}),
                            "7d", "ad"))
    assert not svt["rows"]                        # ad 111 belongs to TEAM_A by tracker clicks
    ov = fbtool.account_overview()
    assert ov["active"] == 1 and ov["ad_issues"][0]["ad_id"] == "999"


def test_fb_status_action(env):
    users()
    run(fbtool.sync_accounts())
    run(fbtool.sync_stats())
    ad = db.one("SELECT * FROM fb_ads WHERE ad_id='111'")
    cabinets.claim(BUYER["id"], ad["account_id"], ad["ad_account_id"])
    a = run(actions.plan_fb_status(access.scope_for(BUYER["id"]), "ad", "111", False, "дорогой CPA"))
    res = run(actions.apply(a["id"], BUYER["id"]))
    assert res["status"] == "applied"
    call = [c for c in env.fb.calls if c["method"] == "status"][-1]
    assert call["account"] == "18965071"
    assert db.one("SELECT effective_status FROM fb_ads WHERE ad_id='111'")["effective_status"] == "PAUSED"


def test_quota_reserve(env):
    db.exe("INSERT INTO fb_quota(day, used, left_reported) VALUES (?, 80, 20)", (fbtool._quota_day(),))
    assert not fbtool.can_spend(1, on_demand=False) and fbtool.can_spend(1, on_demand=True)


def test_alerts_create_disable_draft(env):
    users()
    from datetime import timedelta
    from app import semantics as sem
    for r in env.kt.facts:
        if r["offer_id"] == 438 and r["day"] >= str(sem.today() - timedelta(days=1)):
            r["conversions"] = r["sales"] = r["rejected"] = r["leads"] = 0
    run(scheduler.run_alerts())
    msgs = [c for c in env.tg.calls if c["method"] == "sendMessage"]
    dead = [m for m in msgs if "0 лидов" in m["text"]]
    assert dead
    edit = [c for c in env.tg.calls if c["method"] == "editMessageText"][-1]
    labels = [b["text"] for row in edit["reply_markup"]["inline_keyboard"] for b in row]
    assert any("Применить" in x for x in labels) and any("Разобрать" in x for x in labels)
    # a buyer of the group can confirm a system draft
    aid = next(b["callback_data"].split(":")[1] for row in edit["reply_markup"]["inline_keyboard"] for b in row
               if b.get("callback_data", "").endswith(":ok"))
    assert actions.check_can_confirm(actions.get(aid), BUYER["id"]) is None
    # same alert is not repeated
    n = len(msgs)
    run(scheduler.run_alerts())
    assert len([c for c in env.tg.calls if c["method"] == "sendMessage"]) == n


def test_morning_digest(env):
    users()
    run(scheduler.send_digest())
    t = [c for c in env.tg.calls if c["method"] == "sendMessage"][-1]["text"]
    assert "Утренняя сводка" in t and "По баерам" in t


def test_web_served(env):
    from app.main import app
    with TestClient(app) as c:
        r = c.get("/")
        assert r.status_code == 200 and "KT Pilot" in r.text and "telegram-web-app.js" in r.text
        assert c.get("/assets/app.js").status_code == 200
        assert c.get("/health").json()["ok"] is True


def test_invites_and_owner_group(env):
    users()
    db.set_setting("owner_groups", "4")
    from app.main import app
    oh = {"X-Init-Data": access.sign_init_data(OWNER, config.settings.bot_token)}
    with TestClient(app) as c:
        inv = c.post("/api/invites", json={"role": "buyer", "groups": [5], "label": "BUYER2"}, headers=oh).json()
        assert inv["link"].endswith("inv_" + inv["token"])
        me = c.get("/api/me", headers=oh).json()
        assert {"id": 4, "name": "TEAM_A (овнер)", "owner": True} in me["groups"]
    svt = {"id": 6006, "first_name": "Alex", "username": "svt_buyer"}
    start = {"update_id": 5, "message": {"message_id": 1, "chat": {"id": 6006, "type": "private"}, "from": svt,
                                         "text": "/start inv_" + inv["token"]}}
    run(bot.handle_update(start))
    u = access.get_user(6006)
    assert u["role"] == "buyer" and u["groups"] == [5]
    assert any("подключился" in c.get("text", "") for c in env.tg.calls if c["method"] == "sendMessage")
    other = {"id": 6007, "first_name": "Чужой"}
    start2 = {"update_id": 6, "message": {"message_id": 2, "chat": {"id": 6007, "type": "private"}, "from": other,
                                          "text": "/start inv_" + inv["token"]}}
    run(bot.handle_update(start2))
    assert access.get_user(6007)["role"] == "pending"
    # access request keyboard: owner group is not offered as a buyer group
    run(bot.handle_update(group_msg("@demo_pilot_bot привет", frm={"id": 7070, "first_name": "Н"})))
    req = [c for c in env.tg.calls if c["method"] == "sendMessage" and "просит доступ" in c["text"]][-1]
    labels = [b["text"] for row in req["reply_markup"]["inline_keyboard"] for b in row]
    assert "Овнер (всё)" in labels
    run(bot.handle_update(cb("gp:7070:buyer:0", OWNER)))
    kb = [c for c in env.tg.calls if c["method"] == "editMessageReplyMarkup"][-1]["reply_markup"]["inline_keyboard"]
    picked = [b["text"] for row in kb for b in row]
    assert "BUYER2" in picked and "TEAM_A" not in picked                         # the owner group is not a buyer group
    t = run(__import__("app.digest", fromlist=["x"]).summary_text(access.scope_for(OWNER["id"]), "7d"))
    assert "TEAM_A (овнер)" in t


def test_app_answer_survives_navigation(env):
    """Leaving the chat must not lose the answer: busy -> same job, conversation shows it as pending."""
    import asyncio as _a
    import threading
    import time as _t
    from app import api as app_api
    users()
    from app.main import app
    gate = threading.Event()
    import httpx as _httpx
    from app import llm as _llm

    async def slow_llm(request):
        for _ in range(200):                      # wait without blocking the server loop
            if gate.is_set():
                break
            await _a.sleep(0.05)
        return _httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "Ответ после паузы."}}],
                                          "usage": {"cost": 0.0001}})
    _llm.transport = _httpx.MockTransport(slow_llm)
    h = {"X-Init-Data": access.sign_init_data(BUYER, config.settings.bot_token)}
    with TestClient(app) as c:
        job = c.post("/api/ask", json={"text": "первый вопрос"}, headers=h).json()
        for _ in range(40):
            conv = c.get(f"/api/conversations/{job['conv_id']}", headers=h).json()
            if conv["pending"]:
                break
            _t.sleep(0.05)
        assert conv["pending"]["job_id"] == job["job_id"]                  # reopened chat sees the running answer
        assert c.get("/api/ask/active", headers=h).json()["jobs"][0]["job_id"] == job["job_id"]
        again = c.post("/api/ask", json={"text": "первый вопрос", "conv_id": job["conv_id"]}, headers=h)
        assert again.status_code == 200 and again.json()["busy"] and again.json()["job_id"] == job["job_id"]
        gate.set()
        for _ in range(100):
            j = c.get(f"/api/ask/{job['job_id']}", headers=h).json()
            if j["status"] != "running":
                break
            _t.sleep(0.05)
        assert j["status"] == "done"
        conv = c.get(f"/api/conversations/{job['conv_id']}", headers=h).json()
        assert conv["pending"] is None and [m["role"] for m in conv["messages"]] == ["user", "assistant"]


def test_group_second_question_is_queued(env):
    users()
    bot._inflight.add(BUYER["id"])                        # an answer is in progress
    env.ai.script = [lambda m: {"content": "Ответ на второй."}]
    run(bot.handle_update(group_msg("@demo_pilot_bot второй вопрос", mid=21)))
    assert any("отвечу сразу после" in c.get("text", "") for c in env.tg.calls if c["method"] == "sendMessage")
    assert BUYER["id"] in bot._queued and not env.ai.requests
    bot._inflight.discard(BUYER["id"])
    nxt = bot._queued.pop(BUYER["id"])
    run(bot.answer_question(*nxt))
    assert "Ответ на второй" in [c for c in env.tg.calls if c["method"] == "editMessageText"][-1]["text"]


def test_answer_deadline(env):
    import asyncio as _a
    users()
    from app import agent as ag
    orig_deadline, orig_ask = ag.ASK_DEADLINE, ag.ask

    async def hang(*a, **k):
        await _a.sleep(5)
    ag.ASK_DEADLINE, ag.ask = 0.2, hang
    try:
        ans = run(ag.ask_with_deadline(access.scope_for(BUYER["id"]), access.get_user(BUYER["id"]), "вопрос"))
    finally:
        ag.ASK_DEADLINE, ag.ask = orig_deadline, orig_ask
    assert ans.error and "Не успел ответить" in ans.text
    msgs = db.q("SELECT role, content FROM messages WHERE conv_id=?", (ans.conv_id,))
    assert msgs[-1]["role"] == "assistant" and "Не успел" in msgs[-1]["content"]


def test_private_mode_no_groups(env):
    """TEAM_B-style instance: the bot lives only in DMs; digests and alerts go to subscribers personally."""
    from datetime import timedelta
    from app import semantics as sem
    users()
    access.touch_user(BUYER2)
    access.set_role(BUYER2["id"], "buyer", [5], OWNER["id"])
    config.settings.group_mode = False
    assert db.group_chat_id() == 0
    assert "упомяните" not in bot.help_text() and "напишите мне вопрос" in bot.help_text()
    # added to a group: leaves it and tells the owners
    run(bot.handle_update({"update_id": 9, "my_chat_member": {
        "chat": {"id": -100555, "type": "supergroup", "title": "Случайная"}, "from": OWNER,
        "new_chat_member": {"status": "member", "user": {"id": 9000000001, "is_bot": True}}}}))
    assert any(c["method"] == "leaveChat" and c["chat_id"] == -100555 for c in env.tg.calls)
    assert db.group_chat_id() == 0
    # group messages are ignored
    n = len(env.tg.calls)
    run(bot.handle_update(group_msg("@demo_pilot_bot привет")))
    assert len(env.tg.calls) == n and not env.ai.requests
    # digest: owner is subscribed by default, buyers opt in
    env.tg.calls.clear()
    run(scheduler.send_digest())
    to = {c["chat_id"] for c in env.tg.calls if c["method"] == "sendMessage"}
    assert to == {OWNER["id"]}
    access.set_notify(BUYER["id"], True)
    # alert about a TEAM_A campaign: owner + TEAM_A buyer, not the BUYER2 buyer
    for r in env.kt.facts:
        if r["offer_id"] == 438 and r["day"] >= str(sem.today() - timedelta(days=1)):
            r["conversions"] = r["sales"] = r["rejected"] = r["leads"] = 0
    env.tg.calls.clear()
    access.set_notify(BUYER2["id"], True)
    run(scheduler.run_alerts())
    dead = {c["chat_id"] for c in env.tg.calls if c["method"] == "sendMessage" and "0 лидов" in c["text"]}
    assert dead == {OWNER["id"], BUYER["id"]}
    # the notify toggle button
    run(bot.handle_update({"update_id": 11, "callback_query": {"id": "q9", "from": BUYER, "data": "n:0",
                                                               "message": {"message_id": 5, "chat": {"id": BUYER["id"]}}}}))
    assert not access.notify_enabled(access.get_user(BUYER["id"]))


def test_the_bot_learns_its_name_later_if_telegram_was_out_of_reach_at_start(env):
    """2026-10-10: getMe timed out at three restarts in a row and the bot stopped hearing @mentions in the group."""
    users()
    telegram.bot_username, bot.bot_id = "", 0
    env.ai.script = [lambda m: {"content": "Слышу."}]
    run(bot.handle_update(group_msg("@demo_pilot_bot привет")))
    assert telegram.bot_username == "demo_pilot_bot" and bot.bot_id == 9000000001
    assert any(c["method"] == "editMessageText" and "Слышу" in c.get("text", "") for c in env.tg.calls)


def test_a_morning_digest_lost_to_telegram_is_sent_the_next_minute(env, monkeypatch):
    """2026-10-10 10:01: a connect timeout lost the morning digest for the day."""
    import httpx
    from datetime import datetime
    users()
    real, down = env.tg.handler, {"on": True}

    def flaky(request):
        if down["on"]:
            raise httpx.ConnectTimeout("timed out", request=request)
        return real(request)
    monkeypatch.setattr(telegram, "CONNECT_RETRIES", (0,))
    telegram.transport = httpx.MockTransport(flaky)
    run(telegram.reset_client())
    db.set_setting("digest_hour", "10")
    ten = datetime(2026, 10, 10, 10, 1)
    assert not run(scheduler.morning_digest(ten))
    down["on"] = False
    assert run(scheduler.morning_digest(ten.replace(minute=2)))
    assert not run(scheduler.morning_digest(ten.replace(minute=3)))          # once a day
    assert "Утренняя сводка" in [c for c in env.tg.calls if c["method"] == "sendMessage"][-1]["text"]


def test_an_alert_telegram_did_not_take_is_sent_at_the_next_round(env, monkeypatch):
    """2026-10-10: a CR-drop alert was marked sent before the send, which then failed: nobody saw it."""
    import httpx
    from datetime import timedelta
    from app import semantics as sem
    users()
    for r in env.kt.facts:
        if r["offer_id"] == 438 and r["day"] >= str(sem.today() - timedelta(days=1)):
            r["conversions"] = r["sales"] = r["rejected"] = r["leads"] = 0
    real, down = env.tg.handler, {"on": True}

    def flaky(request):
        if down["on"] and request.url.path.endswith("/sendMessage"):
            raise httpx.ConnectTimeout("timed out", request=request)
        return real(request)
    monkeypatch.setattr(telegram, "CONNECT_RETRIES", (0,))
    telegram.transport = httpx.MockTransport(flaky)
    run(telegram.reset_client())
    run(scheduler.run_alerts())
    assert not db.q("SELECT * FROM notification_deliveries WHERE kind='keitaro' AND status='sent'")
    down["on"] = False
    run(scheduler.run_alerts())
    assert any("0 лидов" in c.get("text", "") for c in env.tg.calls if c["method"] == "sendMessage")
    assert db.q("SELECT * FROM notification_deliveries WHERE kind='keitaro' AND status='sent'")


def test_alerts_wait_out_a_long_telegram_outage(env, monkeypatch):
    """Three rounds of a CR-drop alert failed on 2026-10-10 with the short retries; the alerts task is patient."""
    import httpx
    from datetime import timedelta
    from app import semantics as sem
    users()
    for r in env.kt.facts:
        if r["offer_id"] == 438 and r["day"] >= str(sem.today() - timedelta(days=1)):
            r["conversions"] = r["sales"] = r["rejected"] = r["leads"] = 0
    real, fails = env.tg.handler, {"n": 5}

    def flaky(request):
        if fails["n"] and request.url.path.endswith("/sendMessage"):
            fails["n"] -= 1
            raise httpx.ConnectTimeout("timed out", request=request)
        return real(request)
    monkeypatch.setattr(telegram, "CONNECT_RETRIES", (0,))
    monkeypatch.setattr(telegram, "PATIENT_RETRIES", (0,) * 8)
    telegram.transport = httpx.MockTransport(flaky)
    run(telegram.reset_client())
    run(scheduler.patient_alerts())
    assert any("0 лидов" in c.get("text", "") for c in env.tg.calls if c["method"] == "sendMessage")
