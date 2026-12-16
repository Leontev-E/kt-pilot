"""Offer diagnostics: engagement from pixel tokens, landing analysis, AI copy of an offer with safe edits, split follow-up."""
import json

import pytest

from app import access, actions, bot, db, engagement, landing, playbook, tools
from app import semantics as sem
from tests.conftest import BUYER, OWNER, BUYER2, run
from tests.fakes import LANDING_GOOD, LANDING_VSL, LANDING_WEAK, tool_call

GROUP = -1001000000001


def users():
    access.touch_user(OWNER)
    access.touch_user(BUYER)
    access.set_role(BUYER["id"], "buyer", [4], OWNER["id"])
    access.touch_user(BUYER2)
    access.set_role(BUYER2["id"], "buyer", [5], OWNER["id"])


def ctx(user=BUYER, surface="private"):
    return tools.Ctx(scope=access.scope_for(user["id"]), user=access.get_user(user["id"]), surface=surface, conv_id=None)


# ---------------------------------------------------------------- engagement parsing

def test_time_video_flag_stats():
    t = engagement.time_stats([("5", 20), ("30", 10), ("60", 10), ("", 5), ("abc", 3)], clicks=100)
    assert t["tracked_clicks"] == 40 and t["coverage_pct"] == 40.0
    assert t["avg_sec_all_clicks"] == round((5 * 20 + 30 * 10 + 60 * 10) / 100, 1)
    assert t["left_under_5s_pct"] == 60.0 and t["stayed_30s_pct"] == 20.0 and t["stayed_60s_pct"] == 10.0
    assert t["median_sec_stayed"] == 5
    v = engagement.video_stats([("60/120", 10), ("120/120", 5), ("30/0", 5), ("junk", 9)])
    assert v["viewers"] == 20 and v["video_duration_sec"] == 120
    assert v["reached_50_pct"] == 100.0 and v["reached_95_pct"] == round(100 * 5 / 15, 1)
    assert v["avg_watched_pct"] == round(100 * (0.5 * 10 + 1 * 5) / 15, 1)
    f = engagement.flag_stats([("p", 30), ("pu", 10), ("puf", 10), ("pufd", 5), ("pf", 5), ("x", 50)], clicks=100)
    assert f["video_started_pct"] == 60.0 and f["sound_on_pct"] == 25.0 and f["form_seen_pct"] == 20.0
    assert f["domonetka_pct"] == 5.0 and f["sound_on_of_started_pct"] == round(100 * 25 / 60, 1)
    assert engagement.time_stats([], 10) == {"tracked_clicks": 0}


def test_engagement_tool_scoped(env):
    users()
    day = str(sem.today())
    env.kt.eng_facts = [
        {"day": day, "offer_id": 419, "campaign_group_id": 4, "sub_id_15": "30", "clicks": 900},
        {"day": day, "offer_id": 419, "campaign_group_id": 4, "sub_id_16": "60/120", "clicks": 400},
        {"day": day, "offer_id": 419, "campaign_group_id": 4, "sub_id_19": "puf", "clicks": 300},
        {"day": day, "offer_id": 505, "campaign_group_id": 5, "sub_id_15": "90", "clicks": 150},
    ]
    res = run(tools.run(ctx(), "offer_engagement", {"offer_ids": [419, 505], "period": "today"}))
    ids = [o["offer_id"] for o in res["offers"]]
    assert ids == [419]                                  # BUYER2's offer 505 is outside the buyer's zone
    o = res["offers"][0]
    assert o["time_on_page"]["avg_sec_stayed"] == 30 and o["video"]["avg_watched_pct"] == 50.0
    assert o["events"]["form_seen_pct"] == round(100 * 300 / o["clicks"], 1)
    assert "24.09.2026" in res["data_since"]["video_form_domonetka"]


# ---------------------------------------------------------------- landing analysis and edit safety

def test_page_features_and_access(env):
    users()
    res = run(tools.run(ctx(OWNER), "offer_page", {"offer_id": 419}))
    f = res["features"]
    assert f["video"] and f["review_blocks"] == 2 and f["timer"] and f["discount"] and f["domonetka"] and f["pixel"]
    assert f["form_fields"] == ["name", "phone"] and "Усталость на тренировке" in res["text"] and "domonetkaRaw" not in res["text"]
    # BUYER2 has no traffic on offer 419: no access to its page
    assert "error" in run(tools.run(ctx(BUYER2), "offer_page", {"offer_id": 419}))


def test_validate_edits_protects_code():
    new, applied, problems = landing.validate_edits(LANDING_WEAK, [
        {"find": "<h1>FitTrack браслет</h1>", "replace": "<h1>Нет сил на тренировку? FitTrack браслет</h1>"},
        {"find": "FitTrack браслет", "replace": "X"},                                   # twice on the page
        {"find": 'var headline = "FitTrack', "replace": 'var headline = "Y'},          # inside <script>
        {"find": "<?php echo \"<b>цена</b>\"; ?>", "replace": "<b>цена</b>"},          # removes PHP
        {"find": '<form action="api.php" method="POST">', "replace": "<div>"},          # breaks the form
        {"find": "<button>Отправить</button>", "replace": "<button>Заказать со скидкой</button>"},
    ])
    assert len(applied) == 2 and "Нет сил на тренировку?" in new and "Заказать со скидкой" in new
    assert len(problems) == 4 and 'var headline = "FitTrack браслет"' in new and "<?php" in new and "api.php" in new


def test_similar_offers_ranks_better(env):
    users()
    res = run(tools.run(ctx(), "similar_offers", {"offer_id": 458, "period": "7d"}))
    assert res["target"]["offer_id"] == 458
    better = [o["offer_id"] for o in res["better"]]
    assert better[:2] == [419, 438] and res["basis"].startswith("тот же товар")


# ---------------------------------------------------------------- copy with edits, apply, follow-up, rollback

EDITS = {"not_done": ["Отзывов нет: выдумывать не стал"],
         "edits": [{"find": "<h1>FitTrack браслет</h1>", "replace": "<h1>Нет сил на тренировку? FitTrack браслет</h1>",
                    "why": "Заголовок про боль покупателя"},
                   {"find": "<button>Отправить</button>", "replace": "<button>Заказать со скидкой</button>",
                    "why": "Кнопка заказа конкретнее"},
                   {"find": "<h1>FitTrack браслет</h1>", "replace": "<h1>X</h1><a href='#'>Купить</a>",
                    "why": "Кнопка у заголовка"}]}


def _plan_copy(env, user=BUYER):
    env.ai.script = [lambda m: {"content": json.dumps(EDITS, ensure_ascii=False)}]
    return run(tools.run(ctx(user), "propose_offer_copy", {"offer_id": 458, "goals": ["заголовок про боль"],
                                                             "reason": "CR 0,4% против 3% у похожего"}))


def test_offer_copy_full_flow(env):
    users()
    res = _plan_copy(env)
    lines = "\n".join(res["preview"]["lines"])
    assert res["action_id"] and "Заголовок про боль покупателя" in lines and "Отзывов нет" in lines
    assert "Кнопка у заголовка" not in lines and "Отброшено проверкой правок: 1" in lines      # only what was applied
    assert "Оригинал #458 не трогаем" in lines
    sys_prompt = env.ai.requests[-1]["messages"][0]["content"]
    assert "не выдумывай отзывы" in sys_prompt
    offers_before = len(env.kt.offers)
    a = run(actions.apply(res["action_id"], BUYER["id"]))
    assert a["status"] == "applied", a.get("error")
    nid = a["after"]["offer_id"]
    assert len(env.kt.offers) == offers_before + 1
    assert "Нет сил на тренировку?" in env.kt.files[nid]["index.php"]
    assert env.kt.files[458]["index.php"] == LANDING_WEAK                                  # original untouched
    assert next(o for o in env.kt.offers if o["id"] == nid)["name"].endswith("[AI copy of 458]")
    assert f"Новый оффер: #{nid}" in "\n".join(run(actions.describe(a))["lines"])
    # follow-up in the bot chat: new number + split question with buttons, also stored in the conversation
    run(bot.offer_copy_followup(a, BUYER["id"], BUYER["id"], private=True))
    sent = [c for c in env.tg.calls if c["method"] == "sendMessage"][-1]
    assert f"#{nid}" in sent["text"] and "сплитом" in sent["text"]
    kb = [b for c in env.tg.calls if c["method"] == "editMessageText" for row in (c.get("reply_markup") or {}).get("inline_keyboard", [])
          for b in row]
    assert any(b["text"].startswith(f"Да, добавь оффер #{nid}") for b in kb)
    # rollback = the copy goes to the archive, the original stays
    rb = run(actions.rollback(a["id"], BUYER["id"]))
    assert rb["status"] == "rolled_back"
    assert next(o for o in env.kt.offers if o["id"] == nid)["state"] == "deleted"
    assert next(o for o in env.kt.offers if o["id"] == 458)["state"] == "active"


def test_offer_copy_stale_and_failure_cleanup(env):
    users()
    res = _plan_copy(env)
    env.kt.files[458]["index.php"] = LANDING_WEAK.replace("натуральный", "новый")         # original changed after planning
    n = len(env.kt.offers)
    a = run(actions.apply(res["action_id"], BUYER["id"]))
    assert a["status"] == "stale" and len(env.kt.offers) == n                               # nothing was created
    env.kt.files[458]["index.php"] = LANDING_WEAK
    res = _plan_copy(env)
    env.kt.fail_update_file = True
    a = run(actions.apply(res["action_id"], BUYER["id"]))
    assert a["status"] == "failed"
    copy_ = env.kt.offers[-1]
    assert copy_["id"] != 458 and copy_["state"] == "deleted"                               # half-made copy archived


def test_offer_copy_permissions(env):
    users()
    env.ai.script = [lambda m: {"content": json.dumps(EDITS, ensure_ascii=False)}]
    res = run(tools.run(ctx(BUYER2), "propose_offer_copy", {"offer_id": 458, "goals": ["x"], "reason": "y"}))
    assert "error" in res and "нет трафика" in res["error"]
    access.set_role(BUYER["id"], "viewer", [4], OWNER["id"])
    res = run(tools.run(ctx(BUYER), "propose_offer_copy", {"offer_id": 458, "goals": ["x"], "reason": "y"}))
    assert "error" in res


def test_offer_streams_for_split(env):
    users()
    res = run(tools.run(ctx(), "offer_streams", {"offer_id": 458, "period": "7d"}))
    s = res["streams"][0]
    assert s["stream_id"] == 5 and s["offer_share_now"] == 30 and s["campaign_id"] == 2


def test_agent_flow_bad_cr(env):
    """«Почему плохой конверт» -> the model gets engagement, similar offers and the page, then offers a copy."""
    users()
    env.ai.script = [
        lambda m: tool_call("similar_offers", {"offer_id": 458}),
        lambda m: tool_call("offer_page", {"offer_id": 458}, "c2"),
        lambda m: {"content": "У оффера 458 CR ниже, чем у FitTrack Pro A: нет отзывов, нет видео, заголовок без боли."},
    ]
    from app import agent
    ans = run(agent.ask(access.scope_for(BUYER["id"]), access.get_user(BUYER["id"]), "почему у оффера 458 плохой конверт?",
                        surface="private"))
    assert not ans.error and ans.text.startswith("У оффера 458") and "улучшенную копию оффера 458" in ans.text
    assert ans.clarify["options"] == ["Да, сделай улучшенную копию оффера 458", "Нет, не надо"]
    # a viewer gets the diagnosis without the offer to change anything
    access.set_role(BUYER2["id"], "viewer", [4], OWNER["id"])
    env.ai.script = [lambda m: tool_call("similar_offers", {"offer_id": 458}), lambda m: tool_call("offer_page", {"offer_id": 458}, "c2"),
                     lambda m: {"content": "Разбор."}]
    ans2 = run(agent.ask(access.scope_for(BUYER2["id"]), access.get_user(BUYER2["id"]), "почему 458?", surface="private"))
    assert ans2.clarify is None
    sysmsg = env.ai.requests[0]["messages"][0]["content"]
    assert "propose_offer_copy" in sysmsg and "offer_engagement" in sysmsg
    assert "Никогда не советуй для VSL" in sysmsg and "reached_reveal_pct" in sysmsg
    tool_results = [m for m in env.ai.requests[-1]["messages"] if m.get("role") == "tool"]
    assert any("Усталость" in m["content"] or "FitTrack" in m["content"] for m in tool_results)
    _ = (db, GROUP, pytest)


# ---------------------------------------------------------------- page types and VSL (copy 10476 broke a VSL on 24.09)

def test_detect_page_types():
    assert playbook.detect("US CloudVPN VSL", LANDING_VSL) == "vsl"
    assert playbook.detect("EU FitTrack Pro A", LANDING_GOOD) == "video_prelander"      # video with an open form
    assert playbook.detect("EU FitTrack Pro C", LANDING_WEAK) == "product"
    assert playbook.detect("PE сундук", LANDING_WEAK) == "domonetka"
    assert playbook.detect("CL Q&A короткий чат", LANDING_WEAK) == "chat"
    assert playbook.detect("x", "<h1>Статья</h1><p>текст <a href='{offer}'>ссылка</a></p>") == "prelander"
    cfg = playbook.vsl_config(LANDING_VSL)
    assert cfg["popup3Start"] == 630 and cfg["sale"] == 50                              # commented line ignored
    assert playbook.hidden_ids(LANDING_VSL) == ["vs-popup3", "form-wrap22"]
    txt = playbook.text("vsl")
    assert "Нельзя" in txt and "показывать форму" in txt and "popup3Start" in txt


def test_vsl_edits_cannot_change_the_mechanics():
    """What the editor did to copy 10476 (form shown at once, order buttons, extra intro) is now rejected by code."""
    new, applied, problems = landing.validate_edits(LANDING_VSL, [
        {"find": '<section id="form-wrap22" style="display: none">', "replace": '<section id="form-wrap22" style="display: block">'},
        {"find": '<p class="sub">Досмотрите видео до конца</p>',
         "replace": '<p class="sub">Досмотрите видео до конца</p><a href="#form-wrap22" class="btn">Заказать со скидкой</a>'},
        {"find": '<h1 class="title">Эксперты молчат об этом способе</h1>',
         "replace": '<h1 class="title">Эксперты молчат об этом способе</h1><p>Длинное вступление перед видео</p>'},
        # moving the discount out of the hidden popup: same tags and attributes, other order
        {"find": '<p>Скидка 50%! Осталось 7 штук</p><a class="vs-btn" href="#form-wrap22">Заказать</a></div>',
         "replace": '<a class="vs-btn" href="#form-wrap22">Заказать</a></div><p>Скидка 50%! Осталось 7 штук</p>'},
        {"find": '<div class="vs-popup" id="vs-popup3" style="display: none">', "replace": '<div class="vs-popup" id="vs-popup3">'},
        # allowed: words inside existing elements
        {"find": "Эксперты молчат об этом способе", "replace": "Почему <b>трафик</b> уходит в минус"},
        {"find": "Нажмите, чтобы включить звук", "replace": "Включите звук: нажмите на видео"},
    ])
    assert [a["replace"] for a in applied] == ["Почему <b>трафик</b> уходит в минус", "Включите звук: нажмите на видео"]
    assert len(problems) == 5
    # the same headline in <title> and <h1> changes in both places, but never inside a script
    page = LANDING_VSL.replace("<title>CloudVPN</title>", "<title>Эксперты молчат об этом способе</title>")
    new2, applied2, _ = landing.validate_edits(page, [{"find": "Эксперты молчат об этом способе", "replace": "Новый заголовок без воды"}])
    assert new2.count("Новый заголовок без воды") == 2 and len(applied2) == 1
    in_script = page.replace("sale: 50", "sale: 50, t: 'Эксперты молчат об этом способе'")
    _, applied3, problems3 = landing.validate_edits(in_script, [{"find": "Эксперты молчат об этом способе", "replace": "Y" * 20}])
    assert not applied3 and "внутри скрипта" in problems3[0]
    # a short button caption can be changed as a whole, a short piece of a sentence cannot
    src = '<p>Pedir ahora mismo</p><button type="submit" class="b">Ordenar</button>'
    new4, applied4, problems4 = landing.validate_edits(src, [{"find": "Ordenar", "replace": "Pedir con 50%"},
                                                             {"find": "Pedir", "replace": "Comprar"}])
    assert "Pedir con 50%</button>" in new4 and len(applied4) == 1 and "короткий" in problems4[0]
    assert playbook.hidden_ids(new) == ["vs-popup3", "form-wrap22"] and new.count("<a ") == 1


def test_vsl_page_facts_and_reach_to_offer(env):
    users()
    res = run(tools.run(ctx(), "offer_page", {"offer_id": 522}))
    assert res["type"] == "vsl" and "Нельзя" in res["playbook"]
    v = res["vsl"]
    assert v["reveal_sec"] == 630 and v["video_sec"] == 651 and v["reveal_at_pct_of_video"] == 96.8
    assert v["hidden_until_reveal"] == ["vs-popup3", "form-wrap22"]
    assert engagement.video_stats([("105/651", 300), ("630/651", 10), ("651/651", 5)], 630)["reached_reveal_pct"] == 4.8
    day = str(sem.today())
    env.kt.eng_facts = [{"day": day, "offer_id": 522, "campaign_group_id": 4, "sub_id_16": "105/651", "clicks": 300},
                        {"day": day, "offer_id": 522, "campaign_group_id": 4, "sub_id_16": "630/651", "clicks": 15}]
    o = run(tools.run(ctx(), "offer_engagement", {"offer_ids": [522], "period": "today"}))["offers"][0]
    assert o["video"]["reveal_sec"] == 630 and o["video"]["reached_reveal_pct"] == round(100 * 15 / 315, 1)


def _vsl_viewers(env, n: int) -> None:
    day = str(sem.today())
    env.kt.eng_facts = [{"day": day, "offer_id": 522, "campaign_group_id": 4, "sub_id_16": "105/651", "clicks": n - 15},
                        {"day": day, "offer_id": 522, "campaign_group_id": 4, "sub_id_16": "630/651", "clicks": 15}]


def test_vsl_reveal_test_needs_enough_viewers(env):
    """On 24.09 the model called 85 viewers «enough» for a reveal test: the rule is now enforced by code."""
    users()
    _vsl_viewers(env, 85)
    o = run(tools.run(ctx(), "offer_engagement", {"offer_ids": [522], "period": "7d"}))["offers"][0]["video"]
    assert o["viewers"] == 85 and o["enough_for_reveal_test"] is False and o["min_viewers_for_reveal_test"] == 300
    res = run(tools.run(ctx(), "propose_offer_copy", {"offer_id": 522, "goals": [], "vsl_reveal_sec": 300, "reason": "x"}))
    assert "error" in res and "85 зрителей" in res["error"] and "от 300" in res["error"]
    db.set_setting("vsl_min_viewers", "50")                                    # the owner can change the threshold
    res = run(tools.run(ctx(), "propose_offer_copy", {"offer_id": 522, "goals": [], "vsl_reveal_sec": 300, "reason": "x"}))
    assert res.get("action_id"), res
    sysmsg = run(__import__("app.agent", fromlist=["x"]).system_prompt(access.scope_for(BUYER["id"]),
                                                                       access.get_user(BUYER["id"]), "private"))
    assert "enough_for_reveal_test" in sysmsg and "offer_page.text" in sysmsg


def test_editor_reads_folded_page_and_gets_extra_time(env, monkeypatch):
    """The editor sees the page without svg/scripts/styles; a slow editor extends the answer deadline instead of losing the copy."""
    import asyncio as _a
    from app import agent as ag
    users()
    view = landing.editor_view(LANDING_VSL.replace("<body>", "<body><svg viewBox='0 0 9 9'><path d='M0 0L9 9'/></svg>"))
    assert "popup3Start" not in view and "<script>…</script>" in view and "<path" not in view and "Эксперты молчат" in view
    real = landing.draft_edits

    async def slow_draft(*a, **k):
        await _a.sleep(0.5)
        return await real(*a, **k)
    monkeypatch.setattr(landing, "draft_edits", slow_draft)
    monkeypatch.setattr(ag, "ASK_DEADLINE", 0.25)
    env.ai.script = [lambda m: tool_call("propose_offer_copy", {"offer_id": 522, "goals": ["заголовок про выгоду"], "reason": "x"}),
                     lambda m: {"content": json.dumps({"edits": [{"find": "Эксперты молчат об этом способе",
                                                                  "replace": "Почему защита работает быстрее",
                                                                  "why": "Заголовок про выгоду"}]}, ensure_ascii=False)},
                     lambda m: {"content": "Черновик копии готов, проверьте и нажмите «Применить»."}]
    ans = run(ag.ask_with_deadline(access.scope_for(BUYER["id"]), access.get_user(BUYER["id"]), "да, сделай копию 522",
                                   surface="private"))
    assert not ans.error and ans.actions, ans.text
    editor_msg = env.ai.requests[1]["messages"][1]["content"]
    assert "popup3Start: 630" not in editor_msg and "свёрнуты" in editor_msg
    # a slow ordinary tool still hits the common deadline
    real_similar = landing.similar

    async def slow_similar(*a, **k):
        await _a.sleep(0.5)
        return await real_similar(*a, **k)
    monkeypatch.setattr(landing, "similar", slow_similar)
    env.ai.script = [lambda m: tool_call("similar_offers", {"offer_id": 522}), lambda m: {"content": "Разбор."}]
    ans2 = run(ag.ask_with_deadline(access.scope_for(BUYER["id"]), access.get_user(BUYER["id"]), "похожие на 522?",
                                    surface="private"))
    assert ans2.error and "Не успел ответить" in ans2.text


def test_page_mechanics_read_from_scripts_once(env):
    """Every VSL is different: the page's own scripts are read by the model once per page version, code facts win."""
    users()
    res = run(tools.run(ctx(), "offer_page", {"offer_id": 522}))
    m = res["mechanics"]
    assert m["video_start"] == "autoplay_muted" and m["sound_tap_restarts_video"] is True
    assert m["offer_popup"]["at_sec"] == 630 and m["offer_popup"]["shown_for_sec"] == 30        # from vsConfig, not the model
    trig = {t["trigger"]: t for t in m["form_opens_on"]}
    assert trig["time"]["sec"] == 630 and "close_video" in trig and "other" in trig and "teleport" not in trig
    assert m["scripts_read"] == ["vsl.js"] and m["back_button"] == "none"
    # the model left out the backdrop click: the code found that path and it is added anyway
    assert trig["backdrop_click"]["note"].startswith("найдено кодом") and "z() → j()" in trig["backdrop_click"]["chain"]
    assert len(m["form_reveal_chains_by_code"]) == 4
    sent = env.ai.mech_requests[0]["messages"][1]["content"]
    assert "click на «.close» (d): обработчик → z() → j()" in sent and "ended на «#video» (l): j()" in sent
    assert '<video id="vsl" playsinline muted>' in sent and "popup3Start" in sent and "jquery" not in sent
    run(tools.run(ctx(), "offer_page", {"offer_id": 522}))
    assert len(env.ai.mech_requests) == 1                                                     # cached
    env.kt.files[522]["vsl.js"] += "\n/* new player version */"
    run(tools.run(ctx(), "offer_page", {"offer_id": 522}))
    assert len(env.ai.mech_requests) == 2                                                     # page changed: read again
    env.ai.mechanics = "не JSON"
    env.kt.files[522]["vsl.js"] += "\n/* v3 */"
    res = run(tools.run(ctx(), "offer_page", {"offer_id": 522}))
    assert "error" in res["mechanics"] and res["type"] == "vsl"                               # the page is still returned
    assert "mechanics" not in run(tools.run(ctx(), "offer_page", {"offer_id": 458}))           # no video: nothing to read


def test_reveal_chains_found_by_code():
    from app import mechanics
    from tests.fakes import VSL_JS
    chains = mechanics.reveal_chains(VSL_JS, mechanics.form_markers(LANDING_VSL))
    assert mechanics.form_markers(LANDING_VSL) == ["form-wrap22"]
    assert chains == ["click на «.close» (d): обработчик → z() → j() (показывает скрытую форму)",
                      "click на «div vs-popup popup3» (f): j() (показывает скрытую форму)",
                      "ended на «#video» (l): j() (показывает скрытую форму)",
                      "click на «div vs-fakefs» (p): обработчик → z() → j() (показывает скрытую форму)"]
    assert [mechanics.chain_trigger(c) for c in chains] == ["close_video", "offer_popup_click", "video_end", "backdrop_click"]
    assert mechanics.reveal_chains(VSL_JS, ["no-such-block"]) == []
    assert mechanics.readable("a();" * 200).count("\n") == 199 and mechanics.readable("a();\nb();") == "a();\nb();"
    # 10398: a function that only hides the order popup is not a way to the form, and its name says nothing
    hide = ('function closeOrderPopup(){document.getElementById("form-wrap22").style.display="none"}'
            'document.addEventListener("keydown",function(e){closeOrderPopup()});'
            'document.addEventListener("DOMContentLoaded",function(){closeOrderPopup()});')
    assert mechanics.reveal_chains(hide, ["form-wrap22"]) == []
    assert mechanics.chain_trigger("DOMContentLoaded на «document» (document): обработчик → closeOrderPopup()") == "page_load"
    assert mechanics.chain_trigger("keydown на «document» (document): обработчик → closeX()") == "other"
    show = 'function openForm(){let t=document.querySelector("#form-wrap22");t.classList.remove("hidden")}b.addEventListener("click",openForm)'
    assert mechanics.chain_trigger(mechanics.reveal_chains(show, ["form-wrap22"])[0]) == "button_click"
    # 10398-style jQuery player: the form #order is hidden by the stylesheet, closeOrderPopup shows only the video box
    page = '<div id="order_popup" style="display: none"><form action="api.php"></form></div><div id="container_video"><form id="order" action="api.php"></form></div>'
    assert mechanics.form_markers(page) == ["order_popup", "order"]
    jq = ("$('#video').on('timeupdate', function() {\n  if (x) { $('#popup').fadeIn() }\n}).on('ended', showOrder)\n"
          "$('#popup').on('click', showOrder)\n$('#close').on('click', function() { mute() })\n"
          "document.getElementById('play').addEventListener('click', () => { start() })\n"
          "function showOrder() {\n  $('#video').fadeOut('fast', function() {\n    $('#order').fadeIn('fast')\n  })\n}\n"
          "function closeOrderPopup() {\n  $('#order_popup').fadeOut();\n  $('#container_video').show();\n}\n"
          "document.addEventListener('DOMContentLoaded', function() { closeOrderPopup() })\n"
          "function mute() {}\nfunction start() {}\n")
    chains = mechanics.reveal_chains(jq, mechanics.form_markers(page))
    assert chains == ["ended на «#video»: showOrder() (показывает скрытую форму)",
                      "click на «#popup»: showOrder() (показывает скрытую форму)"]
    assert [mechanics.chain_trigger(c) for c in chains] == ["video_end", "offer_popup_click"]


def test_one_reading_per_player(env):
    """Many offers share one vsl.js: the model reads the player once, each page keeps its own offer second."""
    from app import keitaro, mechanics
    from tests.fakes import VSL_JS
    users()
    other = LANDING_VSL.replace("popup3Start: 630,", "popup3Start: 300,").replace("Эксперты молчат", "Другой заголовок")
    env.kt.files[600] = {"index.php": other, "vsl.js": VSL_JS}
    a = run(mechanics.of(522, LANDING_VSL, run(keitaro.offer_files(522))))
    b = run(mechanics.of(600, other, run(keitaro.offer_files(600))))
    assert len(env.ai.mech_requests) == 1 and b["cached"]
    assert a["offer_popup"]["at_sec"] == 630 and b["offer_popup"]["at_sec"] == 300
    assert {t["trigger"]: t["sec"] for t in b["form_opens_on"]}["time"] == 300
    stored = db.jload(db.q("SELECT data FROM player_mechanics")[0]["data"], {})
    assert stored["offer_popup"]["at_sec"] is None and "back_button" not in stored     # page facts are not stored


def test_mechanics_warmed_ahead_for_busy_video_pages(env):
    from app import scheduler
    assert run(scheduler.warm_mechanics()) == 2                  # 419 (video news) and 522 (VSL); 458 has no video
    assert {int(r["messages"][1]["content"] != "") for r in env.ai.mech_requests} == {1} and len(env.ai.mech_requests) == 2
    assert run(scheduler.warm_mechanics()) == 0                  # cached: nothing is read again


def test_team_notes_about_a_page(env):
    """A buyer's correction («closing the video opens the form») is kept per offer and shown with the page."""
    users()
    res = run(tools.run(ctx(), "save_offer_note", {"offer_id": 522, "note": "Закрытие видео сразу открывает форму"}))
    assert res["ok"] and res["notes"][0]["note"].startswith("Закрытие видео")
    page = run(tools.run(ctx(), "offer_page", {"offer_id": 522}))
    assert page["team_notes"][0]["note"] == "Закрытие видео сразу открывает форму"
    assert "error" in run(tools.run(ctx(BUYER2), "save_offer_note", {"offer_id": 522, "note": "чужой оффер"}))
    assert "error" in run(tools.run(ctx(), "save_offer_note", {"offer_id": 522, "note": " "}))
    access.set_role(BUYER["id"], "viewer", [4], OWNER["id"])
    assert "error" in run(tools.run(ctx(), "save_offer_note", {"offer_id": 522, "note": "наблюдатель не пишет"}))
    sysmsg = run(__import__("app.agent", fromlist=["x"]).system_prompt(access.scope_for(OWNER["id"]),
                                                                       access.get_user(OWNER["id"]), "private"))
    assert "save_offer_note" in sysmsg and "team_notes" in sysmsg


def test_funnel_paths_to_the_order(env):
    f = engagement.funnel_stats([("", "p", 100, 0), ("20/651", "pu", 50, 0), ("60/651", "puf", 40, 4),
                                 ("300/651", "pu", 20, 0), ("630/651", "puf", 10, 3), ("", "", 500, 1),
                                 ("", "pd", 5, 0)], reveal_sec=630)
    g = f["groups"]
    assert f["clicks_with_events"] == 225
    assert g["sound_on"]["clicks"] == 120 and g["no_sound"]["clicks"] == 105
    assert g["form_before_offer"]["clicks"] == 40 and g["form_before_offer"]["cr"] == 10.0
    assert g["form_after_offer"]["clicks"] == 10 and g["form_after_offer"]["cr"] == 30.0 and g["form_after_offer"]["few_data"]
    assert g["reached_offer"]["clicks"] == 10 and g["sound_watch_120_offer"]["clicks"] == 20
    assert g["no_form"]["clicks"] == 175 and g["domonetka"]["clicks"] == 5
    assert "form_seen" in engagement.funnel_stats([("60/100", "puf", 40, 4)])["groups"]    # no offer moment known
    users()
    day = str(sem.today())
    env.kt.eng_facts = [{"day": day, "offer_id": 522, "campaign_group_id": 4, "sub_id_16": "60/651", "sub_id_19": "puf",
                         "clicks": 40, "conversions": 4},
                        {"day": day, "offer_id": 522, "campaign_group_id": 4, "sub_id_16": "630/651", "sub_id_19": "puf",
                         "clicks": 10, "conversions": 3}]
    o = run(tools.run(ctx(), "offer_engagement", {"offer_ids": [522], "period": "today"}))["offers"][0]
    assert o["funnel"]["groups"]["form_before_offer"]["cr"] == 10.0 and o["video"]["reveal_sec"] == 630


def test_vsl_reveal_ab_copy(env):
    users()
    _vsl_viewers(env, 320)
    n_llm = len(env.ai.requests)
    res = run(tools.run(ctx(), "propose_offer_copy", {"offer_id": 522, "goals": [], "vsl_reveal_sec": 300,
                                                       "reason": "до оффера на 630 с доживают 5% зрителей"}))
    assert res["action_id"] and len(env.ai.requests) == n_llm                        # only the offer moment, no LLM call
    assert "300-й секунде ролика вместо 630-й" in "\n".join(res["preview"]["lines"])
    a = run(actions.apply(res["action_id"], BUYER["id"]))
    assert a["status"] == "applied", a.get("error")
    copy_src = env.kt.files[a["after"]["offer_id"]]["index.php"]
    assert playbook.vsl_config(copy_src)["popup3Start"] == 300 and "// popup3Start: 120," in copy_src
    assert playbook.hidden_ids(copy_src) == ["vs-popup3", "form-wrap22"]              # the form stays hidden until then
    assert env.kt.files[522]["index.php"] == LANDING_VSL                                # original untouched
    bad = run(tools.run(ctx(), "propose_offer_copy", {"offer_id": 522, "goals": [], "vsl_reveal_sec": 640, "reason": "x"}))
    assert "error" in bad and "раньше текущего" in bad["error"]
    bad = run(tools.run(ctx(), "propose_offer_copy", {"offer_id": 458, "goals": [], "vsl_reveal_sec": 60, "reason": "x"}))
    assert "error" in bad and "VSL" in bad["error"]


def test_editor_summary_forced_to_russian_and_vsl_playbook_sent(env):
    users()
    env.ai.script = [lambda m: {"content": json.dumps({"not_done": ["Botón más visible: no"],
                                                       "edits": [{"find": "Эксперты молчат об этом способе",
                                                                  "replace": "Почему защита работает быстрее",
                                                                  "why": "Título más claro"}]},
                                                      ensure_ascii=False)}]
    res = run(tools.run(ctx(), "propose_offer_copy", {"offer_id": 522, "goals": ["заголовок про боль"], "reason": "x"}))
    lines = "\n".join(res["preview"]["lines"])
    assert "Título" not in lines and "Botón" not in lines and "Переписан текст в 1 местах" in lines
    user_msg = env.ai.requests[-1]["messages"][1]["content"]
    assert "VSL" in user_msg and "Нельзя" in user_msg and "только СЛОВА" in env.ai.requests[-1]["messages"][0]["content"]



def test_time_on_page_of_the_ones_who_ordered():
    """2026-10-09: how long do the visitors who order spend on offer 557 - the AI had no number for it."""
    rows = [("10", 50, 0, 0), ("60", 20, 2, 0), ("120", 10, 3, 1), ("300", 5, 1, 1), ("", 40, 1, 0)]
    t = engagement.time_stats(rows, clicks=125)
    assert t["ordered"] == {"conversions": 7, "with_time": 6, "avg_sec": 130.0, "median_sec": 120}
    assert t["approved"] == {"sales": 2, "avg_sec": 210.0, "median_sec": 120}
    assert t["tracked_clicks"] == 85
    assert "ordered" not in engagement.time_stats([("60", 10)], clicks=10)


def test_offer_and_campaign_asked_apart(env):
    """2026-10-09: «оффер 557, и отдельно кампания 99» came as one call with both filters - 557 is not in 99."""
    users()
    day = str(sem.today())
    env.kt.facts += [{"day": day, "offer_id": 557, "campaign_id": 125, "campaign_group_id": 4, "clicks": 100, "conversions": 4},
                     {"day": day, "offer_id": 515, "campaign_id": 99, "campaign_group_id": 4, "clicks": 50, "conversions": 2}]
    env.kt.eng_facts = [
        {"day": day, "offer_id": 557, "campaign_id": 125, "campaign_group_id": 4, "sub_id_15": "180", "clicks": 10, "conversions": 4},
        {"day": day, "offer_id": 515, "campaign_id": 99, "campaign_group_id": 4, "sub_id_15": "240", "clicks": 5, "conversions": 2},
    ]
    res = run(tools.run(ctx(OWNER), "offer_engagement", {"offer_ids": [557], "campaign_ids": [99], "period": "today"}))
    assert [o["offer_id"] for o in res["by_offers"]["offers"]] == [557]
    assert res["by_offers"]["offers"][0]["time_on_page"]["ordered"]["avg_sec"] == 180.0
    assert res["by_campaigns"]["all_offers_time_on_page"]["ordered"]["avg_sec"] == 240.0
    assert "отдельно" in res["note"]
