import pytest

import httpx

from app import access, actions, analytics, db, numbers, telegram
from app import semantics as sem
from tests.conftest import BUYER, OWNER, BUYER2, run


def setup_users():
    access.touch_user(OWNER)
    access.touch_user(BUYER)
    access.touch_user(BUYER2)
    access.set_role(BUYER["id"], "buyer", [4], OWNER["id"])
    access.set_role(BUYER2["id"], "buyer", [5], OWNER["id"])


def test_derive_and_wilson():
    r = analytics.derive({"clicks": 1000, "conversions": 20, "sales": 3, "rejected": 12, "sale_revenue": 69,
                          "lead_revenue": 115, "cost": 30, "bots": 50})
    assert r["cr"] == 2.0 and r["approve"] == 15.0 and r["approve_decided"] == 20.0
    assert r["profit"] == 39.0 and r["roi"] == 130.0 and r["epc"] == 0.069 and r["bot_share"] == 5.0
    assert r["forecast"] == 69 + 115 * 0.2
    lo, hi = analytics.wilson(20, 1000)
    assert 1.2 < lo < 2.0 < hi < 3.1
    assert analytics.two_prop_p(30, 1000, 10, 1000) < 0.01
    assert analytics.two_prop_p(10, 1000, 11, 1000) > 0.5


def test_decomposition_adds_up():
    before = {"clicks": 1000, "conversions": 30, "sales": 5, "sale_revenue": 115}
    after = {"clicks": 1200, "conversions": 30, "sales": 4, "sale_revenue": 100}
    d = analytics.decompose(before, after)
    s = d["effect_traffic"] + d["effect_cr"] + d["effect_approve"] + d["effect_payout"]
    assert abs(s - d["revenue_delta"]) < 0.05


def test_periods():
    f, t, _ = sem.period_range("10d")
    assert (t - f).days == 9
    f, t, label = sem.period_range("yesterday")
    assert f == t and label == "Вчера"
    f, t, _ = sem.period_range({"from": "2026-09-10", "to": "2026-09-01"})
    assert f < t


def test_formatting_has_no_long_dashes():
    assert sem.fmt_money(2485) == "$2 485" and sem.fmt_money(0.17) == "$0,170"
    assert sem.fmt_pct(3.456) == "3,5%"
    assert sem.human_value("placement", "an") == "Audience Network"
    assert sem.human_value("placement", "{{placement}}") == "Макрос не подставился"


def test_init_data_roundtrip():
    token = "123456:TEST_TOKEN"
    s = access.sign_init_data({"id": 5001, "first_name": "Т"}, token, "r_abc")
    u = access.validate_init_data(s, token)
    assert u and u["id"] == 5001 and u["_start_param"] == "r_abc"
    assert access.validate_init_data(s.replace("5001", "5002"), token) is None
    assert access.validate_init_data(s, "999:OTHER") is None
    old = access.sign_init_data({"id": 1}, token, auth_date=1000)
    assert access.validate_init_data(old, token) is None


def test_numbers_validator():
    results = [{"rows": [{"cr": 3.42, "clicks": 52300, "sales": 214, "sale_revenue": 4922.0}],
                "total": {"clicks": 60000}}]
    ok = "IG Reels: CR 3,42%, 52 300 кликов, 214 продаж, доход $4 922. Доля 87%"
    assert numbers.unverified(ok, results) == []
    bad = numbers.unverified("CR 7,9% и 1 234 продажи", results)
    assert "7,9%" in bad and "1 234" in bad
    assert numbers.unverified("за 10 дней с 13.09 по 22.09, 3 кампании", results) == []


def test_distribute():
    assert sum(actions.distribute([40, 30, 30], 100)) == 100
    assert actions.distribute([0, 0, 0], 100) == [34, 33, 33]
    assert actions.distribute([1, 1], 55) in ([28, 27], [27, 28])


def test_scope_filters_are_injected(env):
    setup_users()
    sc = access.scope_for(BUYER["id"])
    res = run(analytics.run_report(sc, ["buyer"], "7d"))
    assert [r["buyer_label"] for r in res["rows"]] == ["TEAM_A"]
    body = [r for r in env.kt.requests if r["path"] == "/report/build"][-1]["body"]
    assert {"name": "campaign_group_id", "operator": "IN_LIST", "expression": [4]} in body["filters"]
    owner = run(analytics.run_report(access.scope_for(OWNER["id"]), ["buyer"], "7d"))
    assert {r["buyer_label"] for r in owner["rows"]} == {"TEAM_A", "BUYER2"}


def test_compare_offers_verdicts(env):
    setup_users()
    res = run(analytics.compare_offers(access.scope_for(BUYER["id"]), 2, "7d"))
    st = next(s for s in res["streams"] if s["stream_id"] == 5)
    by = {o["offer_id"]: o for o in st["offers"]}
    assert "лучший CR" in by[419]["verdict"]
    assert "CR достоверно ниже лучшего" in by[458]["verdict"]
    assert run(analytics.compare_offers(access.scope_for(BUYER2["id"]), 2, "7d"))["error"]


def test_plan_apply_and_rollback(env):
    setup_users()
    sc = access.scope_for(BUYER["id"])
    a = run(actions.plan_stream_offers(sc, 5, [{"offer_id": 419, "share": 100}], "лучший CR"))
    assert a["status"] == "pending" and a["risk"] == "low"
    offers = {o["offer_id"]: o for o in a["payload"]["offers"]}
    assert offers[419]["share"] == 100 and offers[438]["state"] == "disabled" and offers[3]["share"] == 0
    d = run(actions.describe(a))
    assert any("40% → 100%" in x for x in d["lines"]) and any("выкл" in x for x in d["lines"])
    # other buyer cannot confirm
    assert actions.check_can_confirm(a, BUYER2["id"])
    res = run(actions.apply(a["id"], BUYER["id"]))
    assert res["status"] == "applied"
    put = env.kt.puts[-1]
    assert put["stream_id"] == 5 and {o["offer_id"] for o in put["body"]["offers"]} == {419, 438, 458, 3}
    assert "filters" not in put["body"]            # filters are not sent, so they stay untouched
    rb = run(actions.rollback(a["id"], BUYER["id"]))
    assert rb["status"] == "applied"
    assert {o["offer_id"]: o["share"] for o in env.kt.streams[5]["offers"]}[419] == 40
    assert actions.get(a["id"])["status"] == "rolled_back"


def test_keep_proportions_for_rest(env):
    setup_users()
    sc = access.scope_for(BUYER["id"])
    a = run(actions.plan_stream_offers(sc, 5, [{"offer_id": 458, "enabled": False}], "0 лидов"))
    sh = {o["offer_id"]: o["share"] for o in a["payload"]["offers"]}
    assert sh[458] == 0 and sh[419] + sh[438] == 100 and sh[419] > sh[438]
    b = run(actions.plan_stream_offers(sc, 5, [{"offer_id": 419, "share": 60}], "больше лучшему"))
    sh = {o["offer_id"]: o["share"] for o in b["payload"]["offers"]}
    assert sh[419] == 60 and sh[438] + sh[458] == 40


def test_stale_plan_is_not_applied(env):
    setup_users()
    sc = access.scope_for(BUYER["id"])
    a = run(actions.plan_stream_offers(sc, 5, [{"offer_id": 419, "share": 100}], "x"))
    env.kt.streams[5]["offers"][0]["share"] = 41            # someone edited the stream in Keitaro
    res = run(actions.apply(a["id"], BUYER["id"]))
    assert res["status"] == "stale" and not env.kt.puts


def test_failed_verification_is_reported(env):
    setup_users()
    env.kt.fail_put_verify = True
    a = run(actions.plan_stream_offers(access.scope_for(BUYER["id"]), 5, [{"offer_id": 419, "share": 100}], "x"))
    res = run(actions.apply(a["id"], BUYER["id"]))
    assert res["status"] == "failed" and "не совпали" in res["error"]


def test_permissions_and_high_risk(env):
    setup_users()
    with pytest.raises(actions.ActionError):
        run(actions.plan_stream_offers(access.scope_for(BUYER2["id"]), 5, [{"offer_id": 419, "share": 100}], "x"))
    a = run(actions.plan_campaign_state(access.scope_for(BUYER["id"]), 2, False, "минус"))
    assert a["risk"] == "high"
    res = run(actions.apply(a["id"], BUYER["id"]))
    assert res["status"] == "needs_approval"
    actions.mark(a["id"], "approved", OWNER["id"])
    res = run(actions.apply(a["id"], OWNER["id"]))
    assert res["status"] == "applied" and env.kt.campaigns[0]["state"] == "disabled"


def test_read_only_mode(env):
    setup_users()
    a = run(actions.plan_stream_offers(access.scope_for(BUYER["id"]), 5, [{"offer_id": 419, "share": 100}], "x"))
    db.set_setting("write_enabled", "0")
    with pytest.raises(actions.ActionError):
        run(actions.apply(a["id"], BUYER["id"]))
    assert not env.kt.puts


def test_problems_detect_dead_offer(env):
    setup_users()
    probs = run(analytics.find_problems(access.scope_for(OWNER["id"])))
    kinds = {p["kind"] for p in probs}
    assert "dead_offer" not in kinds or all(p.get("offer_id") != 419 for p in probs if p["kind"] == "dead_offer")
    # make offer 438 dead yesterday and today
    for r in env.kt.facts:
        if r["offer_id"] == 438 and r["day"] >= str(sem.today() - __import__("datetime").timedelta(days=1)):
            r["conversions"] = r["sales"] = r["rejected"] = r["leads"] = 0
    from app import keitaro
    keitaro.invalidate()
    probs = run(analytics.find_problems(access.scope_for(OWNER["id"])))
    dead = [p for p in probs if p["kind"] == "dead_offer"]
    assert dead and dead[0]["offer_id"] == 438 and dead[0]["suggestion"]["stream_id"] == 5


def test_empty_result_shows_real_values(env):
    setup_users()
    res = run(analytics.run_report(access.scope_for(OWNER["id"]), ["placement"], "7d",
                                   [{"field": "placement", "op": "=", "value": "instagram_reels"}]))
    assert not res["rows"] and any("Instagram_Reels" in n for n in res["notes"])
    assert sem.fmt_money(0) == "$0"


def test_a_connect_timeout_to_telegram_is_tried_again(env, monkeypatch):
    """2026-10-10: a reply was lost to one ConnectTimeout. A request that never connected is safe to send again."""
    real, fails = env.tg.handler, {"n": 2}

    def flaky(request):
        if fails["n"]:
            fails["n"] -= 1
            raise httpx.ConnectTimeout("timed out", request=request)
        return real(request)
    monkeypatch.setattr(telegram, "CONNECT_RETRIES", (0, 0))
    telegram.transport = httpx.MockTransport(flaky)
    run(telegram.reset_client())
    m = run(telegram.send(1, "привет"))
    assert m["message_id"] and [c["method"] for c in env.tg.calls] == ["sendMessage"]
    fails["n"] = 3
    with pytest.raises(telegram.TelegramError):
        run(telegram.send(1, "ещё раз"))


def test_a_reply_to_a_person_waits_out_a_long_outage(env, monkeypatch):
    """Background sends give up after a few tries; a reply in an update's task keeps trying (2026-10-10, 70 s runs)."""
    real, fails = env.tg.handler, {"n": 6}

    def flaky(request):
        if fails["n"]:
            fails["n"] -= 1
            raise httpx.ConnectTimeout("timed out", request=request)
        return real(request)
    monkeypatch.setattr(telegram, "CONNECT_RETRIES", (0, 0))
    monkeypatch.setattr(telegram, "PATIENT_RETRIES", (0,) * 8)
    telegram.transport = httpx.MockTransport(flaky)
    run(telegram.reset_client())
    with pytest.raises(telegram.TelegramError):
        run(telegram.send(1, "фон"))                     # three tries, all inside the outage

    async def reply():
        telegram.be_patient()
        return await telegram.send(1, "ответ")
    fails["n"] = 6
    assert run(reply())["message_id"]


def test_telegram_flood_limit_is_waited_out(env, monkeypatch):
    """2026-10-10 23:04: twenty answers in a minute, one action lost to «Too Many Requests: retry after 9»."""
    real, limited = env.tg.handler, {"n": 1}
    waited = []

    def flood(request):
        if limited["n"]:
            limited["n"] -= 1
            return httpx.Response(429, json={"ok": False, "error_code": 429, "parameters": {"retry_after": 9},
                                             "description": "Too Many Requests: retry after 9"})
        return real(request)

    async def nap(sec):
        waited.append(sec)
    monkeypatch.setattr(telegram.asyncio, "sleep", nap)
    telegram.transport = httpx.MockTransport(flood)
    run(telegram.reset_client())
    assert run(telegram.send(1, "ответ"))["message_id"]
    assert waited == [9.5]
    limited["n"] = 3
    with pytest.raises(telegram.TelegramError):
        run(telegram.send(1, "ещё"))                            # gives up after two waits
