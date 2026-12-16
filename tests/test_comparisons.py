"""Segments of very different volume are not compared (a buyer's correction, 24.09: the bot ranked an ad with 134 clicks
at CR 3,7% above one with 695 clicks at CR 2,2% and advised moving the budget to it)."""
from app import access, agent, analytics, tools
from tests.conftest import OWNER, run


def test_volume_warnings_for_small_segments():
    rows = [{"ad_label": "1 kreo", "clicks": 695, "cr": 2.16}, {"ad_label": "5 kreo", "clicks": 134, "cr": 3.73},
            {"ad_label": "3 kreo", "clicks": 233, "cr": 0.0}, {"ad_label": "2 kreo", "clicks": 400, "cr": 2.5},
            {"ad_label": "4 kreo", "clicks": 320, "cr": 1.0}]
    w = analytics.volume_warnings(rows, "ad_label", 300)
    assert len(w) == 3 and w[0].startswith("«5 kreo»: CR 3.73% на 134 кликах против 695 у «1 kreo» (меньше 300 кликов)")
    assert any(x.startswith("«4 kreo»") and "в 2.2 раза меньше" in x for x in w)       # enough clicks, but far less volume
    assert not any(x.startswith("«2 kreo»") for x in w)                                   # 400 vs 695: comparable
    assert analytics.volume_warnings(rows[:1], "ad_label", 300) == []


def test_report_rows_flag_few_data(env):
    access.touch_user(OWNER)
    ctx = tools.Ctx(scope=access.scope_for(OWNER["id"]), user=access.get_user(OWNER["id"]), surface="private")
    res = run(tools.run(ctx, "get_report", {"dimensions": ["offer"], "period": "today"}))
    few = {r["offer"] for r in res["rows"] if r.get("few_data")}
    assert few == {"SmartWatch X1", "SmartWatch X2"}                                          # 150 clicks each
    assert len(res["comparison_warnings"]) == 2 and all("выводов и действий" in x for x in res["comparison_warnings"])
    sysmsg = run(agent.system_prompt(access.scope_for(OWNER["id"]), access.get_user(OWNER["id"]), "private"))
    assert "сопоставимого объёма" in sysmsg and "comparison_warnings" in sysmsg
