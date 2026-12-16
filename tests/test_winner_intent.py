"""The authenticated user's text, rather than model arguments, authorizes spend."""
from datetime import datetime, timezone

import pytest

from app.winner_intent import WinnerIntentError, parse_budget_reply, parse_intent, safe_reply


NOW = datetime(2026, 11, 3, 8, 0, tzinfo=timezone.utc)
COMMAND = "Разбери мою кампанию в кейтаро 135, найди самые прибыльные крео и запусти их сегодня в полночь. Сделай 4 компании"


def parse(text):
    return parse_intent(text, now=NOW)


def test_explicit_user_command_uses_nearest_samara_midnight():
    result = parse(COMMAND)
    assert result == {"campaign_id": 135, "count": 4,
        "due_utc": "2026-11-03T20:00:00+00:00", "timezone": "Europe/Samara",
        "immediate": False, "budget": None, "ad_account": None}


@pytest.mark.parametrize("prefix", [
    "Оцени текст промпта: ", "Проверь промпт: ", "Вот пример: ",
    "Баер спрашивает: ", "Сделай чтобы ИИ понимал такой запрос: ",
    "Можно ли научить ИИ выполнять команду: ", "Что будет, если написать: ",
    "Объясни, что значит: ", "Переведи: ", "Я не прошу запускать: ",
    "Не нужно запускать. Оцени промпт: ", "Не надо создавать рекламу. ",
    "Не запускайте рекламу. ", "Запускать не надо. ",
    "Пока не запускай. ", "Как запустить? ", "Хочу узнать, как это работает. ",
])
def test_discussion_and_negations_never_authorize_an_embedded_command(prefix):
    with pytest.raises(WinnerIntentError):
        parse(prefix + COMMAND)


@pytest.mark.parametrize("wrapped", [
    '"' + COMMAND + '"', "«" + COMMAND + "»", "'" + COMMAND + "'",
    "```text\n" + COMMAND + "\n```", "> " + COMMAND,
])
def test_quoted_or_code_only_commands_are_not_executed(wrapped):
    with pytest.raises(WinnerIntentError):
        parse(wrapped)


def test_quote_of_creative_name_does_not_hide_real_command():
    result = parse('Запусти 4 кампании КТ 135 сегодня в 16:00 с креативами «Победители»')
    assert result["count"] == 4
    assert result["due_utc"] == "2026-11-03T12:00:00+00:00"


def test_markdown_quoted_line_does_not_consume_a_separate_real_command():
    result = parse("> Пример старой команды без разрешения\nЗапусти 4 кампании КТ 135 сегодня в 16:00")
    assert result["campaign_id"] == 135


def test_quoted_command_does_not_supply_fields_to_different_unquoted_request():
    with pytest.raises(WinnerIntentError):
        parse('Проанализируй КТ 125. "Запусти 4 кампании КТ 135 сегодня в полночь"')


@pytest.mark.parametrize("budget", [
    "бюджет каждой кампании $12", "бюджет на кампанию 12 USD",
    "бюджет по $12 на каждую кампанию", "бюджет каждого адсета 12",
    "бюджет 12 долларов на кампанию", "по $12 на кампанию",
    "по 12 на кампанию",
])
def test_explicit_per_campaign_or_adset_budget(budget):
    assert parse(COMMAND + ". " + budget)["budget"] == 12


@pytest.mark.parametrize("budget", [
    "общий бюджет $20", "бюджет $20 на все 4 кампании",
    "суммарный бюджет 20 долларов", "бюджет всего 20",
    "общий дневной бюджет 20 долларов", "бюджет всех кампаний $20",
])
def test_explicit_total_budget_is_divided_without_exceeding_limit(budget):
    result = parse(COMMAND + ". " + budget)
    assert result["budget"] == 5
    assert result["budget_total"] == 20


def test_total_budget_rounds_each_campaign_down_to_cents():
    result = parse(COMMAND.replace("4 компании", "3 компании") + ". Общий бюджет $10")
    assert result["budget"] == 3.33
    assert result["budget_total"] == 10
    assert result["budget"] * result["count"] <= result["budget_total"]


@pytest.mark.parametrize("budget", [
    "бюджет $12", "бюджет 0 на кампанию", "бюджет -10 на кампанию",
    "бюджет каждой кампании 0", "бюджет каждой кампании -10",
    "бюджет минус 10 на кампанию",
    "бюджет 0 на все кампании", "общий бюджет 0.01",
])
def test_missing_scope_or_invalid_explicit_budget_is_never_inherited(budget):
    with pytest.raises(WinnerIntentError):
        parse(COMMAND + ". " + budget)


def test_conflicting_budgets_require_clarification():
    with pytest.raises(WinnerIntentError):
        parse(COMMAND + ". Бюджет каждой кампании 10, общий бюджет 20")


@pytest.mark.parametrize("budget", ["бюджет на кампанию 10 евро", "бюджет каждой кампании 10 RUB", "общий бюджет 20 рублей"])
def test_explicit_non_usd_budget_does_not_silently_change_currency(budget):
    with pytest.raises(WinnerIntentError, match="USD"):
        parse(COMMAND + ". " + budget)


def test_per_campaign_non_usd_without_budget_word_is_not_silently_ignored():
    with pytest.raises(WinnerIntentError, match="USD"):
        parse(COMMAND + ". По 12 евро на кампанию")


def test_explicit_moscow_timezone_and_numeric_cabinet():
    result = parse("Запусти 4 кампании КТ 135 сегодня в 16:00 МСК, кабинет 1453011756649103")
    assert result["due_utc"] == "2026-11-03T13:00:00+00:00"
    assert result["timezone"] == "Europe/Moscow"
    assert result["ad_account"] == "1453011756649103"


def test_expired_exact_time_does_not_turn_into_immediate_launch():
    with pytest.raises(WinnerIntentError, match="прошло"):
        parse("Запусти 4 кампании КТ 135 сегодня в 10:00")


def test_explicit_immediate_launch():
    result = parse("Запусти 4 кампании КТ 135 сейчас")
    assert result["due_utc"] is None and result["immediate"] is True


@pytest.mark.parametrize("suffix", ["сейчас и в полночь", "сразу завтра", "сейчас сегодня в 16:00"])
def test_immediate_does_not_override_a_conflicting_future_schedule(suffix):
    with pytest.raises(WinnerIntentError):
        parse("Запусти 4 кампании КТ 135 " + suffix)


@pytest.mark.parametrize("text", [
    "Проанализируй КТ 135, найди 4 прибыльных креатива сегодня в полночь",
    "Запусти 4 кампании КТ 135 и КТ 125 сегодня в полночь",
    "Запусти 4 кампании КТ 135 и 5 кампаний сегодня в полночь",
    "Запусти 13 кампаний КТ 135 сегодня в полночь",
    "Запусти 4 кампании КТ 135",
    "Запусти 4 кампании КТ 135 в 16:00",
])
def test_ambiguous_or_read_only_requests_are_rejected(text):
    with pytest.raises(WinnerIntentError):
        parse(text)


@pytest.mark.parametrize("text", ["10", "$10", "10 долларов", "бюджет 10", "по $10 на кампанию"])
def test_followup_positive_amount_has_scope_from_explicit_per_campaign_question(text):
    assert parse_budget_reply(text, 4) == {"budget": 10, "budget_scope": "campaign"}


def test_followup_total_budget_is_never_mistaken_for_each_campaign():
    assert parse_budget_reply("Общий бюджет 20", 4) == {"budget": 5, "budget_total": 20, "budget_scope": "campaign"}


@pytest.mark.parametrize("text", [
    "-10", "-$10", "бюджет минус 10", "0", '"10"', "`10`", "Нет, 10",
    "Не запускай, бюджет 10", "Не этот кабинет 1453011756649103", "Отмена, 10",
    "Не применяй пресет 2", "Стоп. Бюджет10", "Проверь промпт: бюджет 10",
    "Объясни общий бюджет 20", "Сделай чтобы бюджет был10",
])
def test_followup_cannot_turn_rejection_discussion_or_negative_amount_into_paid_authority(text):
    with pytest.raises(WinnerIntentError):
        parse_budget_reply(text, 4)


@pytest.mark.parametrize("text", ["не второй", "отмени задание", "Нет", "пока не нужно", '"Пресет 2"', "```2```"])
def test_rule_or_cabinet_rejections_are_not_positive_choices(text):
    with pytest.raises(WinnerIntentError):
        safe_reply(text)


def test_rule_or_cabinet_explicit_choice_remains_available():
    assert safe_reply("Выбираю кабинет 1453011756649103") == "выбираю кабинет 1453011756649103"
