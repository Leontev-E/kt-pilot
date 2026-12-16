"""Local UI preview on fake data: .venv/Scripts/python tests/dev_server.py  ->  http://127.0.0.1:8765/?dev=100000001"""
import asyncio
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update({
    "BOT_TOKEN": "123456:TEST_TOKEN", "GROUP_CHAT_ID": "-1001000000001", "WEBHOOK_SECRET": "dev",
    "PUBLIC_URL": "http://127.0.0.1:8765", "KEITARO_URL": "https://kt.example", "KEITARO_API_KEY": "k",
    "LLM_KEY": "llm", "FBTOOL_KEY": "fbk", "OWNER_TG_IDS": "100000001", "BACKGROUND_TASKS": "0", "DEV_MODE": "1", "BOT_USERNAME": "demo_pilot_bot", "BULKA_BASE_URL": "https://bulka.example.test/api", "BULKA_UI_URL": "https://bulka.example.test/#connections",
    "DB_PATH": os.path.join(tempfile.mkdtemp(), "dev.db"),
    # DEV_FB_AGENT=http://127.0.0.1:8091: the Meta agent (EMBEDDED=1, MOCK=1, API_DEV_TOKEN) under /fb/?dev=<token>
    "FB_AGENT_URL": os.environ.get("DEV_FB_AGENT", ""), "FB_AGENT_SECRET": "dev" if os.environ.get("DEV_FB_AGENT") else "",
    # DEV_BRIDGE=http://127.0.0.1:8099 with DEV_BRIDGE_SECRET: the real FBTool bridge behind the launch screen
    "FBTOOL_BRIDGE_URL": os.environ.get("DEV_BRIDGE", "http://bridge-fixture.invalid"),
    "FBTOOL_BRIDGE_SECRET": os.environ.get("DEV_BRIDGE_SECRET", "local"),
})

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402

from app import access, actions, autopilot, bridge, db, fbtool, keitaro, llm, rule_presets, telegram  # noqa: E402
from app.main import app  # noqa: E402
from tests.fakes import FakeFBTool, FakeKeitaro, FakeLLM, FakeTelegram, tool_call  # noqa: E402

kt, tg, ai, fb = FakeKeitaro(), FakeTelegram(), FakeLLM(), FakeFBTool()
keitaro.transport = httpx.MockTransport(kt.handler)
telegram.transport = httpx.MockTransport(tg.handler)
llm.transport = httpx.MockTransport(ai.handler)
if os.environ.get("DEV_LLM_DELAY"):
    async def _slow_llm(request, _d=float(os.environ["DEV_LLM_DELAY"])):
        await asyncio.sleep(_d)
        return ai.handler(request)
    llm.transport = httpx.MockTransport(_slow_llm)
fbtool.transport = httpx.MockTransport(fb.handler)
if not os.environ.get("DEV_BRIDGE"):
    bridge.transport = httpx.MockTransport(lambda request: httpx.Response(404, json={"detail": "No bridge fixture"}))


def title(short, long):
    return f"{short} {long}" if os.environ.get("DEV_LONG_NAMES") == "1" else short


PROFILE = "9100"
PROFILE_NAME = title("QA FBTool", "Рекламный профиль для длинных имён на мобильном экране")
CAMPAIGN = title("QA Mexico", "18.09.26_RME_FITTRACK_Demo_MX_3939_qa.landing [QA] fallback Copy #1")
CREATIVE = title("creative", "QA_Demo_FitTrack_Band_VersionWithLongUnbrokenProductionFileName_001") + ".mp4"
CABINETS = [{"id": str(8100 + i), "name": title(f"QA кабинет {i + 1}",
             "КабинетСРекламнымИменемБезПробелов Demo FitTrack Северный регион"),
             "mine": True, "usable": i < 17, "pixel": "9000" if i % 2 == 0 else None} for i in range(18)]
PRESET = {"id": "qa-preset", "name": title("QA связка", "Demo FitTrack запуск по расписанию"), "geo": "MX"}
RULE = {"id": "101", "name": title("QA пауза", "Пауза адсета по превышению дневного порога расхода"),
        "group_id": "8", "group_name": "Контроль расходов", "conditions_summary": "spent > 20", "action_summary": "PAUSE"}
EDITOR = {"name": RULE["name"], "entity_type": "ADSET", "effective_status": "ACTIVE", "execution_type": "PAUSE",
          "conditions": [{"field": "spent", "operator": "GREATER_THAN", "value": "20"}]}
RULE_ACTION = {"template_id": RULE["id"], "name": RULE["name"], "action": "PAUSE", "scope": "ADSET",
               "status": "ACTIVE", "timezone": None, "details": EDITOR}
NO_RULE_WRITE = {"read_only": True, "write_disabled_reason": "Изменения не отправляются в FBTool."}


def stamp(hours=0):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def limits(account=PROFILE):
    auto = db.setting_bool("fb_dsl_auto_sync")
    items = []
    for i, cabinet in enumerate(CABINETS if account == PROFILE else []):
        freshness = ("fresh", "stale", "unknown")[i % 3]
        known = freshness != "unknown"
        stale = freshness != "fresh"
        items.append({"account": PROFILE, "ad_account_id": cabinet["id"], "name": cabinet["name"],
                      "freshness": freshness, "stale": stale, "daily_spend_limit": "250" if known else None,
                      "daily_spend_remaining": "180" if known else None, "currency": "USD" if known else None,
                      "dsl_status": "known" if known else "unknown", "spend_cap": None, "source_error": None,
                      "synced_at": stamp(26 if stale else 0) if known else None, "planned_queue_budget": None,
                      "auto_from_fbtool": auto})
    return {"ok": True, "auto_from_fbtool": auto, "items": items, "stale_after_seconds": 86400,
            "profiles": [{"account": account, "synced_at": stamp(26), "stale": True, "freshness": "stale", "error": None}] if items else []}


def rule_cabinet(index):
    row = CABINETS[index]
    known = index == 0
    return {"ok": True, "read_only": True, "account": PROFILE, "ad_account_id": row["id"],
            "name": row["name"], "account_name": PROFILE_NAME, "identity_status": "confirmed" if known else "unknown",
            "external_rules_label": "Внешние правила подтверждены" if known else "Внешние правила неизвестны",
            "attached_instances": [{"id": "301", "name": RULE["name"], "summary": "PAUSE"}] if known else [],
            "effective_rules": [{**RULE_ACTION, "operation": "attached", "instance_id": "301"}] if known else [],
            "conflicts": [], "local_preset": None, "error": None, "synced_at": stamp() if known else None}


def launch_plan():
    jobs = [{"slot_index": i + 1, "creative": CREATIVE, "ad_account": c["id"], "ad_account_name": c["name"],
             "stage_status": "attached" if i < 15 else "requires_verification",
             "verification_reason": "Нет квитанции: результат нужно сверить" if i >= 15 else None}
            for i, c in enumerate(CABINETS[:17])]
    chunks = [{"id": f"qa-batch-{index}", "status": "done" if index == 1 else "requires_verification",
               "done": sum(j["stage_status"] == "attached" for j in part), "total": len(part), "jobs": part}
              for index, part in enumerate((jobs[:12], jobs[12:]), 1)]
    return {"plan_id": "qa-plan", "status": "requires_verification", "chunk_count": 2, "chunk_size": 12,
            "campaign_name": CAMPAIGN, "requires_verification": 2, "total_campaigns": len(jobs),
            "stage_counts": {"attached": 15, "requires_verification": 2}, "chunks": chunks}


async def wave2_fixture(request):
    path = request.url.path.removeprefix("/api/fb/")
    method = request.method
    if method == "GET":
        if path == "daily-limits":
            return limits(request.query_params.get("account", PROFILE))
        if path == "ad-accounts":
            rows = [{**c, "daily_limit": limit} for c, limit in zip(CABINETS, limits()["items"], strict=True)]
            return {"ad_accounts": rows if request.query_params.get("account") == PROFILE else []}
        if path == "cabinets":
            return {"mine": [{"account": PROFILE, "ad_account": c["id"], "name": c["name"], "account_name": PROFILE_NAME}
                             for c in CABINETS]}
        if path == "campaign/2":
            return {"campaign": {"id": 2, "name": CAMPAIGN}, "geo": {"codes": ["MX"], "agree": True},
                    "link": "https://keitaro.example/" + "LongTrackingAlias" * 8,
                    "buyer": "QA-buyer", "preset": PRESET, "preset_options": [PRESET]}
        if path == "batches":
            return {"plans": [launch_plan()], "batches": [launch_plan()["chunks"][0]]}
        if path == "launch-plan/qa-plan":
            return launch_plan()
        if path == "batch/qa-batch-1":
            return launch_plan()["chunks"][0]
        if path == "autorules/overview":
            return {**NO_RULE_WRITE, "ok": False, "templates": [RULE], "groups": [{"id": "8", "name": RULE["group_name"]}],
                    "cabinets": [rule_cabinet(i) for i in range(len(CABINETS))], "conflicts": [], "local_presets": [],
                    "profile_errors": [{"account": "9200", "error": {"code": "oauth", "message": "Beta OAuth: сеанс истёк"}}],
                    "synced_at": stamp()}
        if path == "autorules/template/101":
            return {"ok": True, "read_only": True, "template": RULE, "details": EDITOR, "mappings": [],
                    "effective_rules": [{**RULE_ACTION, "operation": "template"}], "synced_at": stamp()}
        if path == "autorules/cabinet" and request.query_params.get("account") == PROFILE:
            for i, cabin in enumerate(CABINETS):
                if cabin["id"] == request.query_params.get("ad_account_id"):
                    return rule_cabinet(i)
        winner = {"id": "qa-winner", "status": "needs_attention", "campaign_id": 2, "campaign_name": CAMPAIGN,
                  "structure": "1-3-1", "budget_total": "45", "due_samara": stamp(),
                  "candidates": [{"filename": CREATIVE, "budget": 15, "profit": 91, "sales": 3, "leads": 15}],
                  "error": "Сверьте результат в автопилоте"}
        copy = {"id": "qa-copy", "status": "paused", "source_campaign_name": CAMPAIGN,
                "source_campaign_id": "812000000000000", "campaign_id": "812000000000001", "ad_account": "8100",
                "budget_total": "45", "created_ids": {"adsets": ["812000000000002"], "ads": ["812000000000003"]}}
        fixtures = {"state": {"ok": True, "can_launch": True, "write_enabled": True, "is_owner": True, "dry_run": True},
                    "accounts": {"accounts": [{"id": PROFILE, "name": PROFILE_NAME}]},
                    "campaigns": {"campaigns": [{"id": 2, "name": CAMPAIGN, "group": "QA"}]},
                    "presets": {"presets": [PRESET]}, "launch-rule-options": {"presets": [], "default_eligible": True},
                    "pages": {"pages": [], "by_ad_account": {}},
                    "winner-launches": {"jobs": [winner]}, "winner-launches/qa-winner": winner,
                    "campaign-copies": {"jobs": [copy]}, "campaign-copies/qa-copy": copy}
        return fixtures.get(path)
    if method == "POST" and path == "media":
        async with request.form() as form:
            return {"files": [{"id": "creative-1", "path": f"qa/{upload.filename}", "name": upload.filename, "size": upload.size}
                              for upload in form.getlist("files")]}
    if method == "POST" and path in {"daily-limits/settings", "daily-limits/refresh", "launch", "autorules/preview"}:
        body = await request.json() if await request.body() else {}
        if path == "daily-limits/settings" and isinstance(body.get("auto_from_fbtool"), bool):
            db.set_setting("fb_dsl_auto_sync", "1" if body["auto_from_fbtool"] else "0")
            return {"ok": True, "auto_from_fbtool": body["auto_from_fbtool"]}
        if path == "daily-limits/refresh":
            return limits(body.get("account", PROFILE))
        if path == "launch" and body.get("preview") is True and body.get("creatives") and body.get("account") == PROFILE:
            by_id = {row["ad_account_id"]: row for row in limits()["items"]}
            chosen = body.get("ad_accounts", [])
            if not chosen or not set(chosen) <= set(by_id):
                return None
            pairs = [{"ad_account_id": aid, "ad_account_name": by_id[aid]["name"],
                      "creative_filename": body["creatives"][i % len(body["creatives"])]["name"],
                      "estimated_daily_budget": "45", "daily_limit": by_id[aid]} for i, aid in enumerate(chosen)]
            return {"plan_id": "qa-draft", "preset": PRESET["id"], "pairs": pairs, "total_campaigns": len(pairs),
                    "estimated_total_budget": str(45 * len(pairs)), "chunk_count": (len(pairs) + 11) // 12, "chunk_size": 12,
                    "conflicts": [{"code": "daily_limit_unknown", "severity": "warning", "message": "Дневной лимит неизвестен"}]}
        if path == "autorules/preview" and body.get("action") == "attach" and body.get("type") == "rule" and body.get("rule") == RULE["id"]:
            requested = {(t["account"], aid) for t in body.get("targets", []) for aid in t["ad_accounts"]}
            targets = [{"account": PROFILE, "ad_account_id": c["id"]} for c in CABINETS if (PROFILE, c["id"]) in requested]
            if targets and len(targets) == len(requested):
                return {**NO_RULE_WRITE, "ok": True, "target_cabinets": targets, "conflicts": [],
                        "effective_actions": [{**RULE_ACTION, "operation": "attach"}],
                        "warnings": ["Проверьте локальные правила перед применением вне KT Pilot."]}
    return None


@app.middleware("http")
async def local_wave2_fixtures(request, call_next):
    if request.url.path == "/__qa__/wave2":
        fixture_only = not (os.environ.get("DEV_BRIDGE") or os.environ.get("DEV_FB_AGENT"))
        return JSONResponse({"fixture_only": fixture_only, "long_names": os.environ.get("DEV_LONG_NAMES") == "1"})
    if not os.environ.get("DEV_BRIDGE") and request.url.path.startswith("/api/fb/"):
        mock = await wave2_fixture(request)
        if mock is not None:
            return JSONResponse(mock)
        if request.method != "GET":
            return JSONResponse({"detail": "Запись запрещена в локальном стенде"}, status_code=405)
    return await call_next(request)

if os.environ.get("DEV_LONG_NAMES"):
    # TEAM_B-like data: long offer and campaign names to catch layout overflow
    _long_o = {419: "EU FitTrack(pro) demonet - land-1 + prelend chat v2", 438: "DE SmartWatch adnetwork - VSL+HLS_2 fallback",
               458: "US CloudVPN partner3 (free)(7261) Быстрая защита трафика"}
    for o in kt.offers:
        o["name"] = _long_o.get(o["id"], o["name"])
    for r in kt.facts:
        r["offer"] = _long_o.get(r["offer_id"], r["offer"])
        if r["campaign_id"] == 2:
            r["campaign"] = "18.09.26_RME_FITTRACK_Demo_MX_3939_qa.landing [RME] fallback Copy #1"
    for c in kt.campaigns:
        if c["id"] == 2:
            c["name"] = "18.09.26_RME_FITTRACK_Demo_MX_3939_qa.landing [RME] fallback Copy #1"


def script_llm():
    ai.script = [
        lambda m: tool_call("get_report", {"dimensions": ["placement"], "period": "10d", "sort_by": "sales"}),
        lambda m: tool_call("propose_offer_split", {"stream_id": 5, "changes": [{"offer_id": 458, "enabled": False}],
                                                    "reason": "CR 0,4% на 3 500 кликах, достоверно ниже лучшего"}, "c2"),
        lambda m: {"content": "За 10 дней лучший по продажам <b>IG Reels</b>: CR 2,1%, EPC $0,06.\n"
                              "• <b>Audience Network</b> без лидов, его стоит исключить в адсетах.\n"
                              "Предлагаю выключить в потоке «Основа» оффер FitTrack Pro C: CR достоверно ниже лучшего."},
    ] * 3


async def seed():
    owner = {"id": 100000001, "first_name": "Owner", "username": "owner_demo"}
    access.touch_user(owner)
    access.touch_user({"id": 5001, "first_name": "Тимур", "username": "timur"})
    access.set_role(5001, "buyer", [4], 100000001)
    access.touch_user({"id": 5003, "first_name": "Новичок"})
    db.set_setting("owner_groups", "4")
    db.set_setting("fb_dsl_auto_sync", "0")
    autopilot.manage("812000000000000", PROFILE, CABINETS[0]["id"], CAMPAIGN, 2, owner["id"])
    rule_presets.create(owner["id"], title("QA правила", "Дневной контроль Demo FitTrack"), rule_presets.default_config())
    access.create_invite("buyer", [5], 100000001, "BUYER2")
    await fbtool.sync_accounts()
    await fbtool.sync_stats()
    sc = access.scope_for(100000001)
    a = await actions.plan_stream_offers(sc, 5, [{"offer_id": 419, "share": 60}], "Больше трафика лучшему офферу")
    await actions.apply(a["id"], 100000001)
    await actions.plan_stream_offers(sc, 5, [{"offer_id": 458, "enabled": False}], "0,4% CR на 3 500 кликах")
    await keitaro.reset_client()


if __name__ == "__main__":
    asyncio.run(seed())
    script_llm()
    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="warning")
