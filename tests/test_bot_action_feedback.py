from app import access, actions, bot
from tests.conftest import OWNER, run


def test_rejected_approval_never_reports_success(env, monkeypatch):
    access.touch_user(OWNER)
    a = run(actions.plan_campaign_state(access.scope_for(OWNER["id"]), 2, False))

    def denied(*args, **kwargs):
        raise actions.ActionError("Доступ к изменению отозван")

    monkeypatch.setattr(actions, "mark", denied)
    run(bot._action_button({"id": "cq"}, a["id"], "approve", OWNER["id"], OWNER["id"], 1))
    callbacks = [c for c in env.tg.calls if c.get("method") == "answerCallbackQuery"]
    assert len(callbacks) == 1
    assert callbacks[0]["text"] == "Доступ к изменению отозван"
    assert callbacks[0].get("show_alert")


def test_stale_cancel_button_reports_already_processed(env):
    access.touch_user(OWNER)
    a = run(actions.plan_campaign_state(access.scope_for(OWNER["id"]), 2, False))
    actions.mark(a["id"], "applied")
    run(bot._action_button({"id": "cq"}, a["id"], "no", OWNER["id"], OWNER["id"], 1))
    callbacks = [c for c in env.tg.calls if c.get("method") == "answerCallbackQuery"]
    assert callbacks[-1]["text"] == "Уже обработано"
    assert actions.get(a["id"])["status"] == "applied"
