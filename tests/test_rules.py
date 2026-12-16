"""The buyer's brief, paragraph by paragraph (zaliv.md)."""
from datetime import datetime, timedelta

from app import rules
from app.rules import AdsetView, decide

NOW = datetime(2026, 10, 7, 12, 0)


def view(**kw):
    base = dict(adset_id="as1", name="UZ // DemoOffer - 1", campaign_id="c1", campaign_name="UZ // DemoOffer",
                status="ACTIVE", ad_status="ACTIVE")
    base.update(kw)
    return AdsetView(**base)


def ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat()


# ---------------------------------------------------------------- п. 8: new ad sets without leads

def test_spent_the_threshold_without_leads_is_a_stop():
    d = decide(view(spend=0.70, leads=0), now=NOW)
    assert d.action == "stop_adset" and d.rule == "8"
    assert not d.confirm                                   # the owner's call: stops are done, then reported
    assert "0,70" in d.reason.replace(".", ",") and "лидов нет" in d.reason


def test_a_stop_asks_again_once_taken_out_of_the_automatic_actions():
    assert decide(view(spend=0.70, leads=0), {"auto_actions": []}, now=NOW).confirm


def test_an_adset_with_leads_is_never_deleted_without_asking_whatever_the_settings():
    d = decide(view(spend=3.0, leads=1, status="PAUSED"), {"auto_actions": ["stop_adset", "delete_adset"]},
               now=NOW, review=True)
    assert d.action == "delete_adset" and d.confirm


def test_an_adset_that_brought_nothing_is_deleted_without_asking_unless_the_owner_turns_it_off():
    """Owner, 2026-10-16: no lead in Keitaro, none in Facebook, no approve - no question needed."""
    d = decide(view(spend=0.90, leads=0, status="PAUSED"), now=NOW, review=True)
    assert d.action == "delete_adset" and not d.confirm
    d = decide(view(spend=0.90, leads=0, leads_fb=1, status="PAUSED"), now=NOW, review=True)
    assert d.action == "delete_adset" and d.confirm                  # Facebook saw a lead: ask
    d = decide(view(spend=0.90, leads=0, status="PAUSED"), {"auto_delete_no_leads": False}, now=NOW, review=True)
    assert d.confirm


def test_an_adset_in_profit_is_neither_stopped_nor_deleted_over_its_cpl():
    """2026-10-16: 11___120 - 3 leads, an approve, $18 profit - was put up for deletion over a CPL of $1.65."""
    running = view(spend=4.95, leads=3, sales=1, revenue=23.0, status="ACTIVE")
    assert decide(running, now=NOW) is None
    stopped = view(spend=4.95, leads=3, sales=1, revenue=23.0, status="PAUSED", stage=rules.STOPPED)
    d = decide(stopped, now=NOW, review=True)
    assert d.action == "start_adset" and "в плюсе" in d.reason
    losing = view(spend=40.0, leads=10, sales=1, revenue=23.0, status="ACTIVE")       # an approve, still at a loss
    assert decide(losing, now=NOW).action == "stop_adset"


def test_the_report_of_an_automatic_stop_has_the_figures_and_what_comes_next():
    v = view(spend=0.75, leads=0, leads_fb=0)
    d = decide(v, now=NOW)
    t = rules.report_text(v, d, "остановить адсет - выполнено", True)
    assert t.startswith("✅ <b>Действие выполнено</b>\nостановить адсет: автоматически")
    assert "Расход Meta Ads: $0.75" in t and "Результат: остановить адсет - выполнено" in t
    assert "23:00" in t and "Разрешаете" not in t
    assert "Статус до действия: ACTIVE" in t and "Прибыль: -$0.75" in t
    failed = rules.report_text(v, d, "FBTool не выполнил действие", False)
    assert "Попробую снова" in failed and "23:00" not in failed


def test_under_the_threshold_nothing_happens():
    assert decide(view(spend=0.59, leads=0), now=NOW) is None          # $0.60 since 2026-10-10 (owner)


def test_a_late_lead_brings_the_adset_back():
    d = decide(view(spend=0.80, leads=1, status="PAUSED", stage=rules.NEW), now=NOW)
    assert d.action == "start_adset" and not d.confirm          # automatic since 2026-10-10
    assert d.stage == rules.HOOKED


def test_a_late_lead_too_expensive_goes_to_deletion_in_the_review():
    v = view(spend=3.0, leads=1, status="PAUSED", stage=rules.NEW)
    assert decide(v, now=NOW) is None                         # not in the half-hourly check
    d = decide(v, now=NOW, review=True)
    assert d.action == "delete_adset" and d.rule == "11"


def test_stopped_without_any_late_lead_is_a_deletion_candidate_in_the_review():
    v = view(spend=0.90, leads=0, status="PAUSED")
    assert decide(v, now=NOW) is None
    d = decide(v, now=NOW, review=True)
    assert d.action == "delete_adset" and d.stage == rules.TO_DELETE


# ---------------------------------------------------------------- п. 9: leads that cost too much

def test_cpl_above_the_limit_is_a_stop():
    d = decide(view(spend=4.0, leads=2), now=NOW)        # $2.00 a lead
    assert d.action == "stop_adset" and d.rule == "9" and not d.confirm


def test_cpl_exactly_at_the_limit_is_still_hooked():
    assert decide(view(spend=3.0, leads=2), now=NOW) is None    # $1.50 exactly


def test_a_hooked_adset_under_eleven_leads_is_left_alone():
    assert decide(view(spend=7.0, leads=10), now=NOW) is None


# ---------------------------------------------------------------- п. 3: Keitaro wins

def test_facebook_showing_no_lead_does_not_stop_an_adset_the_tracker_has_a_lead_for():
    assert decide(view(spend=1.0, leads=1, leads_fb=0), now=NOW) is None


def test_a_mismatch_is_reported_on_the_proposal():
    d = decide(view(spend=18.0, leads=13, leads_fb=9), now=NOW)     # CPL $1.38, so п. 12 applies
    assert d.action == "stop_ad"
    assert any("расходятся" in n for n in d.notes)


def test_cpl_is_checked_before_the_lead_count():
    """20 / 13 is $1.54: п. 9 stops the ad set rather than п. 12 pausing the ad."""
    d = decide(view(spend=20.0, leads=13, sales=0), now=NOW)
    assert d.action == "stop_adset" and d.rule == "9"


# ---------------------------------------------------------------- п. 12-13: thirteen leads, no approve

def test_thirteen_leads_without_approve_pauses_the_ad_for_four_days():
    d = decide(view(spend=18.0, leads=13, sales=0), now=NOW)
    assert d.action == "stop_ad" and d.rule == "12"
    assert d.wait_days == 4 and d.stage == rules.WAIT_APPROVE


def test_an_approve_in_profit_restarts_the_ad():
    v = view(spend=18.0, leads=13, sales=1, revenue=30.0, ad_status="PAUSED",
             stage=rules.WAIT_APPROVE, ad_paused_at=ago(1))
    d = decide(v, now=NOW)
    assert d.action == "start_ad" and d.rule == "13"


def test_an_approve_still_in_loss_does_not_restart_the_ad():
    v = view(spend=40.0, leads=13, sales=1, revenue=10.0, ad_status="PAUSED",
             stage=rules.WAIT_APPROVE, ad_paused_at=ago(1))
    assert decide(v, now=NOW) is None


def test_four_full_days_without_an_approve_proposes_deletion():
    v = view(spend=18.0, leads=13, sales=0, ad_status="PAUSED",
             stage=rules.WAIT_APPROVE, ad_paused_at=ago(4))
    d = decide(v, now=NOW)
    assert d.action == "delete_adset" and d.rule == "13"


def test_three_days_is_not_yet_four():
    v = view(spend=18.0, leads=13, sales=0, ad_status="PAUSED",
             stage=rules.WAIT_APPROVE, ad_paused_at=ago(3))
    assert decide(v, now=NOW) is None


# ---------------------------------------------------------------- п. 17-18: ten unprofitable copies

def test_ten_unprofitable_copies_pause_the_original_ad():
    d = decide(view(spend=20.0, leads=15, sales=2, revenue=15.0, unprofitable_streak=10), now=NOW)
    assert d.action == "stop_ad" and d.rule == "17" and d.wait_days == 3


def test_ten_unprofitable_copies_leave_a_profitable_ad_running():
    # 2026-10-17..19: п. 17 stopped a copy with ROI 108% and п. 13 restarted it, every three hours
    assert decide(view(spend=20.0, leads=15, sales=2, revenue=25.0, unprofitable_streak=10), now=NOW) is None


def test_after_three_days_without_approve_the_campaign_is_paused():
    v = view(spend=20.0, leads=15, sales=0, ad_status="PAUSED", stage=rules.WAIT_COPIES, ad_paused_at=ago(3))
    d = decide(v, now=NOW)
    assert d.action == "stop_campaign" and d.rule == "18"


# ---------------------------------------------------------------- п. 10: midnight

def test_midnight_starts_adset_level_pauses_only():
    res = rules.midnight_restarts([
        view(adset_id="a", status="PAUSED", stage=rules.STOPPED),
        view(adset_id="b", status="PAUSED", ad_status="PAUSED", stage=rules.WAIT_APPROVE),
        view(adset_id="c", status="PAUSED", stage=rules.TO_DELETE),
        view(adset_id="d", status="ACTIVE"),
    ])
    assert [v.adset_id for v in res["start"]] == ["a"]
    assert {h["adset_id"] for h in res["held"]} == {"b", "c"}


# ---------------------------------------------------------------- п. 14-17: copies at 14:00

def test_only_hooked_adsets_with_leads_are_copied():
    res = rules.copy_candidates([
        view(adset_id="good", spend=3.0, leads=3, sales=1, revenue=20.0, dup_enabled=True),
        view(adset_id="nolead", spend=2.0, leads=0, dup_enabled=True),
        view(adset_id="pricey", spend=6.0, leads=2, dup_enabled=True),
        view(adset_id="offdup", spend=3.0, leads=3, dup_enabled=False),
    ])
    assert [v.adset_id for v in res["chosen"]] == ["good"]
    whys = {s["adset_id"]: s["why"] for s in res["skipped"]}
    assert "нет лидов" in whys["nolead"] and "CPL" in whys["pricey"]
    assert "offdup" not in whys          # duplication was never asked for, so it is not a candidate


def test_copies_do_not_bypass_an_ad_pause_while_waiting_for_approves():
    waiting = view(adset_id="waiting", spend=14.14, leads=13, sales=0,
                   dup_enabled=True, stage=rules.WAIT_APPROVE, ad_status="PAUSED")
    winner = view(adset_id="winner", spend=22.49, leads=16, sales=1, revenue=23,
                  dup_enabled=True)
    result = rules.copy_candidates([waiting, winner])
    assert [v.adset_id for v in result["chosen"]] == ["winner"]
    assert any(s["adset_id"] == "waiting" for s in result["skipped"])


def test_profitable_adsets_are_chosen_before_hooked_ones():
    res = rules.copy_candidates([
        view(adset_id="hooked", spend=4.0, leads=4, sales=0, revenue=0.0, dup_enabled=True),
        view(adset_id="profit", spend=4.0, leads=4, sales=2, revenue=30.0, dup_enabled=True),
    ])
    assert [v.adset_id for v in res["chosen"]] == ["profit", "hooked"]
    assert res["only_tests"] is False


def test_ten_test_copies_stop_a_bundle_that_never_became_profitable():
    res = rules.copy_candidates([view(adset_id="t", spend=4.0, leads=4, revenue=0.0,
                                      dup_enabled=True, test_copies=10)])
    assert res["chosen"] == [] and res["only_tests"] is True
    assert "тестовых копий" in res["skipped"][0]["why"]


def test_test_copies_do_not_block_once_something_in_the_bundle_is_profitable():
    res = rules.copy_candidates([
        view(adset_id="t", bundle="b", spend=4.0, leads=4, revenue=0.0, dup_enabled=True, test_copies=10),
        view(adset_id="p", bundle="b", spend=4.0, leads=4, sales=2, revenue=30.0, dup_enabled=True),
    ])
    assert {v.adset_id for v in res["chosen"]} == {"t", "p"}


def test_a_profitable_copy_is_a_candidate():
    """2026-10-09: the only profitable ad set was a copy; 14:00 copied its unprofitable original instead."""
    res = rules.copy_candidates([
        view(adset_id="orig", bundle="orig", spend=36.0, leads=29, revenue=0.0, dup_enabled=True, test_copies=2),
        view(adset_id="cp", bundle="orig", is_copy=True, spend=30.0, leads=36, sales=2, revenue=46.0, dup_enabled=True),
    ])
    assert [v.adset_id for v in res["chosen"]] == ["cp", "orig"]
    assert res["profitable_bundles"] == {"orig"}


def test_the_test_copy_limit_is_per_bundle():
    res = rules.copy_candidates([
        view(adset_id="t", bundle="t", spend=4.0, leads=4, revenue=0.0, dup_enabled=True, test_copies=10),
        view(adset_id="p", bundle="p", spend=4.0, leads=4, sales=2, revenue=30.0, dup_enabled=True),
    ])
    assert [v.adset_id for v in res["chosen"]] == ["p"]
    assert "тестовых копий" in res["skipped"][0]["why"]


def test_an_unprofitable_streak_stops_copying():
    res = rules.copy_candidates([view(adset_id="s", spend=4.0, leads=4, sales=2, revenue=30.0,
                                      dup_enabled=True, unprofitable_streak=10)])
    assert res["chosen"] == [] and "подряд без прибыли" in res["skipped"][0]["why"]


# ---------------------------------------------------------------- п. 5: the message a person answers

def test_the_proposal_has_every_field_the_brief_asks_for():
    v = view(spend=18.0, leads=13, leads_fb=12, sales=0)
    text = rules.proposal_text(v, decide(v, now=NOW))
    for field in ("Предлагаемое действие", "Кампания", "ID кампании", "Адсет", "ID адсета", "Текущий статус",
                  "Расход Meta Ads", "Лиды Meta Ads", "Лиды Keitaro", "Фактический CPL по Keitaro",
                  "Апрувы", "Доход", "Прибыль", "ROI", "Причина действия",
                  "Разрешаете выполнить это действие?"):
        assert field in text, field
    assert "Период ожидания: 4 полных дня" in text


def test_profit_and_roi_follow_the_brief():
    v = view(spend=10.0, leads=5, sales=2, revenue=25.0)
    assert v.cpl == 2.0 and v.profit == 15.0 and v.roi == 150.0 and v.profitable


def test_roi_is_unknown_without_spend():
    assert view(spend=0.0, leads=1, revenue=5.0).roi is None


# ---------------------------------------------------------------- how soon the next check comes

def test_an_adset_close_to_a_stop_asks_for_a_sooner_check():
    assert rules.near_stop(view(spend=0.31, leads=0))                  # half of $0.60 spent without a lead
    assert not rules.near_stop(view(spend=0.25, leads=0))
    assert rules.near_stop(view(spend=2.2, leads=2))                   # $1.10 a lead, limit $1.50
    assert not rules.near_stop(view(spend=1.2, leads=2))
    assert not rules.near_stop(view(spend=0.9, leads=0, status="PAUSED"))


def test_a_stop_on_cpl_is_not_undone_by_a_few_cents_of_spend():
    """2026-10-08 00:45: stopped at $4.55 / 3 leads = $1.517; ten minutes later FBTool read $4.47 and the ad set
    was offered back at $1.49 with the same three leads. п. 9 restarts only on additional leads."""
    v = view(spend=4.47, leads=3, status="PAUSED", stage=rules.STOPPED, leads_at_stop=3)
    assert decide(v, now=NOW) is None
    v.leads = 4
    assert decide(v, now=NOW).action == "start_adset"


def test_without_new_leads_it_stays_a_deletion_candidate():
    v = view(spend=4.47, leads=3, status="PAUSED", stage=rules.STOPPED, leads_at_stop=3)
    d = decide(v, now=NOW, review=True)
    assert d.action == "delete_adset" and "новых лидов нет" in d.reason


def test_every_reversible_action_is_automatic_and_deleting_still_asks():
    """2026-10-10: the owner wants the brief's actions done without asking; a deletion cannot be undone."""
    assert set(rules.DEFAULTS["auto_actions"]) == {"stop_adset", "start_adset", "stop_ad", "start_ad", "stop_campaign"}
    d = decide(view(spend=18.0, leads=13, status="ACTIVE"), now=NOW)
    assert d.action == "stop_ad" and not d.confirm
    d = decide(view(spend=3.0, leads=1, status="PAUSED"), {"auto_actions": ["delete_adset"]}, now=NOW, review=True)
    assert d.action == "delete_adset" and d.confirm


# ---------------------------------------------------------------- the day stop (owner, 2026-10-10)

def test_the_stop_without_leads_is_at_sixty_cents():
    d = decide(view(spend=0.60, leads=0), now=NOW)
    assert d.action == "stop_adset" and d.rule == "8"


def test_a_working_adset_spending_five_dollars_today_without_a_lead_stops_until_midnight():
    """12 dost_fee, 2026-10-10: $6.26 that day with no lead, lifetime CPL $1.14 - п. 9 never fired."""
    v = view(spend=11.4, leads=10, spend_today=5.2, leads_today=0, stage=rules.HOOKED)
    d = decide(v, now=NOW)
    assert d.action == "stop_adset" and d.rule == rules.DAY_RULE and d.stage == rules.DAY_PAUSED
    assert not d.confirm and "$5.20" in d.reason
    assert decide(view(spend=11.4, leads=10, spend_today=4.9, leads_today=0), now=NOW) is None
    assert decide(view(spend=11.4, leads=10, spend_today=8.0, leads_today=1), now=NOW) is None
    assert decide(view(spend=11.4, leads=10, spend_today=8.0, leads_today=0), {"day_spend_no_leads": 0},
                  now=NOW) is None                                  # switched off


def test_a_day_paused_adset_waits_for_midnight_or_a_lead_and_is_never_deleted():
    paused = dict(spend=11.4, leads=10, spend_today=5.2, status="PAUSED", stage=rules.DAY_PAUSED)
    assert decide(view(**paused, leads_today=0), now=NOW) is None
    assert decide(view(**paused, leads_today=0), now=NOW, review=True) is None      # no deletion question at 23:00
    d = decide(view(**{**paused, "leads": 11}, leads_today=1), now=NOW)
    assert d.action == "start_adset" and d.stage == rules.HOOKED
    assert [v.adset_id for v in rules.midnight_restarts([view(**paused)])["start"]] == ["as1"]


def test_a_day_without_leads_close_to_five_dollars_checks_sooner():
    assert rules.near_stop(view(spend=9.0, leads=10, spend_today=3.6, leads_today=0))   # lifetime CPL $0.90
    assert not rules.near_stop(view(spend=9.0, leads=10, spend_today=3.6, leads_today=1))
