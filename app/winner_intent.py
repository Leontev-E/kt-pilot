"""Conservative authorization from the original, authenticated user's text.

Quoted prompts describe possible actions; they cannot grant paid-write authority.
Money is accepted only when its scope is explicit, including an overall ceiling.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from zoneinfo import ZoneInfo


SAMARA = "Europe/Samara"
MAX_COUNT = 12


class WinnerIntentError(ValueError):
    def __init__(self,message,field=None):
        super().__init__(message)
        self.field=field


def _unquoted(text):
    text = re.sub(r"(?m)^\s*>[^\n]*$", " ", text)
    return re.sub(r'''(?s)```.*?```|~~~.*?~~~|`[^`]*`|«[^»]*»|“[^”]*”|"[^"]*"|(?<!\w)'[^']*'(?!\w)''', " ", text)


def _non_discussion(text):
    if re.match(r'^\s*(?:нет|отмена|стоп)\b',text):
        raise WinnerIntentError('Поручение не разрешает запуск; реклама не создавалась')
    if re.search(r"\b(?:пример\w*|(?:оцени|проверь|улучши|отредактируй|переведи|объясни)\s+(?:текст\s+)?(?:промпт|команд|запрос|пример)|"
                 r"сделай\s+(?:чтобы|что\s+бы)|(?:можно\s+ли|научи\w*)\s|что\s+будет\s*,?\s*если|"
                 r"(?:баер|покупатель|пользователь)\s+(?:пишет|спрашивает)|как\s+(?:мне\s+)?(?:запуст|созда)|"
                 r"объясни|переведи|хочу\s+(?:узнать|понять))", text):
        raise WinnerIntentError("Для запуска нужна прямая команда, а не обсуждение или проверка промпта")
    if re.search(r"\bне\s+(?:(?:нужно|надо|стоит|прошу|разрешаю|хочу|пока|сейчас|ничего|тебя)\s+){0,4}"
                 r"(?:запус|запуст|созда|созд|перезапус|перезапуст|дела|делай)|"
                 r"\b(?:запускать|создавать|перезапускать)\s+(?:пока\s+)?не\s+(?:надо|нужно|стоит)|"
                 r"\b(?:нельзя|запрещено)\s+(?:запус|запуст|созда|созд)", text):
        raise WinnerIntentError("Поручение запрещает запуск; реклама не создавалась")
    if re.search(r'\bне\s+(?:нужно|надо|хочу|разрешаю)\b[^.!?\n]{0,100}\b(?:запустить|перезапустить|создать)\b',text):
        raise WinnerIntentError('Поручение запрещает запуск; реклама не создавалась')


def _explicit_command(text):
    _non_discussion(text)
    imperative=re.search(r"\b(?:запусти(?:те)?|перезапусти(?:те)?|создай(?:те)?|сделай(?:те)?|можешь\s+запустить)\b",text)
    direct_infinitive=re.match(r'^\s*(?:да\s*[,!:]?\s+)?(?:запустить|перезапустить|создать)\b',text)
    requested_infinitive=re.search(r'\b(?:нужно|надо|прошу|хочу)\b[^.!?\n]{0,100}\b(?:запустить|перезапустить|создать)\b',text)
    if requested_infinitive and re.search(r'\b(?:почему|когда|расскажи|подскажи|узнать|понять|проверить|смогу)\b',text):
        requested_infinitive=None
    if not imperative and not direct_infinitive and not requested_infinitive:
        raise WinnerIntentError("Для запуска нужна прямая команда пользователя")


def safe_reply(text):
    """A clarification is a positive choice only; cancellations never select IDs."""
    text = _unquoted(str(text or "").lower().replace("ё", "е")).strip()
    _non_discussion(text)
    if not text or re.search(r"\b(?:не|нет|стоп|отмен\w*|неверно)\b", text):
        raise WinnerIntentError("Уточнение не разрешает запуск. Задание не продолжено")
    return text


def parse_budget_reply(text, count, *, default_scope='campaign'):
    """Use bare amounts only after an explicit question about each campaign."""
    text = safe_reply(text)
    if not isinstance(count, int) or not 1 <= count <= MAX_COUNT:
        raise WinnerIntentError("Некорректное количество кампаний")
    bare = re.fullmatch(r"(?:бюджет\s*)?(?:\$\s*)?([+-]?\d+(?:[.,]\d+)?)\s*(?:usd|доллар(?:а|ов)?|\$)?", text)
    if bare:
        text = ("бюджет каждого адсета " if default_scope=='adset' else "бюджет каждой кампании ") + bare[1]
    budget, total, scope = _money(text, count)
    if budget is None:
        raise WinnerIntentError("Укажите положительный бюджет одной кампании или общий бюджет всех кампаний")
    result = {"budget": budget,'budget_scope':scope}
    if total is not None:
        result["budget_total"] = total
    return result


def _money(text, count):
    # First extract only amounts tied to the word 'budget' or explicit 'per ...'.
    # Never interpret the campaign count, account ID or start time as money.
    amount = r"[+-]?\d+(?:[.,]\d+)?"
    expression = re.compile(r"\bбюджет\w*(?P<before>[^0-9$;\n.!?]{0,65}?)\s*(?:\$\s*)?(?P<amount>" + amount + r")(?P<after>[^;\n.!?]{0,65})")
    matches = list(expression.finditer(text))
    if not matches:
        per = re.search(r"\bпо\s*(?:\$\s*)?(?P<amount>" + amount + r")\s*(?P<after>[^;\n.!?]{0,30}?на\s+(?:кажд\w*\s+)?(?:кампани|компани|адсет)\w*)", text)
        if not per:
            per=re.search(r'(?:\$\s*)?(?P<amount>'+amount+r')\s*(?:usd|доллар(?:а|ов)?|\$)?\s*(?P<after>на\s+(?:кажд\w*\s+)?адсет\w*)',text)
        matches = [per] if per else []
    if not matches:
        return None, None, None
    budgets = []
    for match in matches:
        groups = match.groupdict()
        units = (groups.get("before") or "") + " " + (groups.get("after") or "")
        if re.search(r"[€₽£¥]|\b(?:eur|rub|uzs|gbp|uah|kzt|cny|cad|aud|brl|inr|jpy|pln|try|gel|aed|"
                     r"евро|руб\w*|сум(?:а|ов|ы)?|тенге|гривн\w*|фунт\w*|юан\w*)\b", units):
            raise WinnerIntentError("Для этого запуска укажите бюджет в USD; конвертация другой валюты не выполняется")
        raw = groups["amount"].replace(",", ".")
        # A lazy prefix must not consume the sign and turn '-10' into '+10'.
        if (groups.get("before") or "").rstrip().endswith("-") or re.search(r"\bминус\s*$", groups.get("before") or ""):
            raw = "-" + raw.lstrip("+")
        try:
            value = Decimal(raw)
        except InvalidOperation:
            raise WinnerIntentError("Некорректный бюджет") from None
        if not value.is_finite() or value <= 0 or value > Decimal("10000000"):
            raise WinnerIntentError("Укажите положительный бюджет запуска")
        scope = (groups.get("before") or "") + " " + (groups.get("after") or "")
        # 'Общий бюджет' places the scope before the matched 'бюджет'.
        preceding = text[max(0, match.start() - 24):match.start()]
        total = bool(re.search(r"(?:общ\w*|суммарн\w*)(?:\s+(?:дневн|суточн)\w*)?\s*$", preceding) or
                     re.search(r"\b(?:общ\w*|суммарн\w*|всего|на\s+все(?:х)?\b|всех\s+(?:кампани|компани|адсет)\w*)", scope))
        each = bool(re.search(r"\b(?:кажд\w*|одн\w*)\s+(?:кампани|компани|адсет)\w*|"
                              r"\b(?:на|для)\s+(?:кажд\w*\s+)?(?:кампани|компани|адсет)\w*", scope))
        if total and each:
            raise WinnerIntentError("Уточните бюджет: общий для всех кампаний или на каждую кампанию")
        if not total and not each:
            raise WinnerIntentError("Уточните бюджет: общий для всех кампаний или на каждую кампанию")
        adset_scope=bool(re.search(r'\b(?:на|для)\s+(?:кажд\w*\s+)?адсет\w*|\b(?:кажд\w*|одн\w*)\s+адсет\w*',scope))
        campaign_scope=bool(re.search(r'\b(?:на|для)\s+(?:кажд\w*\s+)?(?:кампани|компани)\w*|\b(?:кажд\w*|одн\w*)\s+(?:кампани|компани)\w*',scope))
        if adset_scope and campaign_scope:raise WinnerIntentError('Уточните бюджет: одного адсета или всей кампании')
        per_campaign = (value / count if total else value).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if per_campaign <= 0:
            raise WinnerIntentError("Общего бюджета недостаточно для указанного количества кампаний")
        budgets.append((per_campaign, value if total else None, 'adset' if adset_scope and not total else 'campaign'))
    if len(budgets) != 1:
        raise WinnerIntentError("Указано несколько бюджетов; уточните один бюджет запуска")
    per_campaign, total, scope = budgets[0]
    return float(per_campaign), float(total) if total is not None else None, scope


def parse_intent(text, now=None, *, campaigns=None):
    now = now or datetime.now(timezone.utc)
    text = _unquoted(str(text or "").lower().replace("ё", "е"))
    _explicit_command(text)
    kids = {int(x) for x in re.findall(r"(?:кейтаро|keitaro|\bкт)\s*#?\s*(\d+)", text)}
    if not kids:
        kids = {int(x) for x in re.findall(r"(?:кампани[юяи]|компани[юяи])\s*#\s*(\d+)", text)}
    if not kids and campaigns is not None:
        # Only canonical names from the server's scoped tracker catalog may resolve a missing ID.
        canonical=lambda value:re.sub(r'[\W_]+',' ',str(value).lower()).strip()
        query=' '+canonical(text)+' '
        values=campaigns.values() if isinstance(campaigns,dict) else campaigns
        kids={int(c['id']) for c in values if c.get('id') and canonical(c.get('name')) and ' '+canonical(c['name'])+' ' in query}
        if not kids:
            # A shortened product + buyer name is valid only when the scoped
            # server catalog identifies one primary campaign. Technical variants
            # retain their distinct words and cannot win by a partial overlap.
            values=campaigns.values() if isinstance(campaigns,dict) else campaigns
            query_words=set(canonical(text).split())
            generic={'pilot','пилот','quiz','квиз','main','основная','campaign','кампания'}
            for c in values:
                name=str(c.get('name') or '')
                if name.lstrip().startswith('~'):continue
                words=set(canonical(name).split())-generic
                geo=re.match(r'^\s*([a-z]{2})\s*//',name.lower())
                if geo:words.discard(geo[1])
                if words and words<=query_words:kids.add(int(c['id']))
    counts = {int(x) for x in re.findall(r"\b(\d+)\s*(?:нов\w*\s+)?(?:кампани|компани)\w*", text)}
    counts.update(int(x) for x in re.findall(r'\b(\d+)\s+по\s+(?:кт|кейтаро|keitaro)\s*#?\s*\d+',text))
    if not counts and re.search(r'\b(?:крео|креатив\w*)\b',text):
        counts={int(x) for x in re.findall(r'\b(\d+)\s*(?:штук\w*|крео|креатив\w*)\b',text)}
    if len(kids) != 1 or next(iter(kids)) <= 0:
        raise WinnerIntentError("Укажите один номер кампании Keitaro, например КТ 135",field='campaign')
    if len(counts) != 1 or not 1 <= next(iter(counts)) <= MAX_COUNT:
        raise WinnerIntentError("Укажите количество новых кампаний от 1 до 12",field='count')
    count = next(iter(counts))
    tz = "Europe/Moscow" if re.search(r"\bмск\b|москв", text) else SAMARA
    local = now.astimezone(ZoneInfo(tz))
    months=('января','февраля','марта','апреля','мая','июня','июля','августа','сентября','октября','ноября','декабря')
    named_dates=set()
    for match in re.finditer(r'\b(\d{1,2})\s+('+ '|'.join(months)+r')(?:\s+(20\d{2}))?\b',text):
        try:named_dates.add(datetime(int(match[3] or local.year),months.index(match[2])+1,int(match[1])).date().isoformat())
        except ValueError:raise WinnerIntentError('Неверная дата запуска',field='time') from None
    spoken=list(re.finditer(r'\b(?:на|в)\s+(\d{1,2})\s+(утра|ночи|вечера|дня)\b',text))
    for match in reversed(spoken):
        hour=int(match[1]);part=match[2]
        if not 0<=hour<=23:raise WinnerIntentError('Неверное время запуска',field='time')
        if part in ('вечера','дня') and hour<12:hour+=12
        if part in ('утра','ночи') and hour==12:hour=0
        text=text[:match.start()]+f'в {hour:02}:00'+text[match.end():]
    immediate = bool(re.search(r"\bсейчас\b|\bсразу\b", text))
    if immediate and (named_dates or re.search(r"полноч|\bзавтра\b|\b\d{4}-\d{2}-\d{2}\b|\b(?:[01]?\d|2[0-3]):[0-5]\d\b", text)):
        raise WinnerIntentError("Укажите одно время запуска: сейчас или по расписанию")
    due = None
    if not immediate:
        day = local.date() + timedelta(days=1 if "завтра" in text else 0)
        dates = set(re.findall(r"\b\d{4}-\d{2}-\d{2}\b", text)) | named_dates
        if len(dates) > 1:
            raise WinnerIntentError("Укажите одну дату запуска")
        if dates:
            try:
                day = datetime.fromisoformat(next(iter(dates))).date()
            except ValueError:
                raise WinnerIntentError("Неверная дата запуска") from None
        clocks = set(re.findall(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b", text))
        if len(clocks) > 1:
            raise WinnerIntentError("Укажите одно время запуска")
        if re.search(r"полноч|\b00:00\b", text):
            if not dates:
                day = local.date() + timedelta(days=1)
            hour, minute = 0, 0
        else:
            if not clocks:
                raise WinnerIntentError("Укажите время запуска: сейчас, в полночь или HH:MM с часовым поясом",field='time')
            if not dates and not re.search(r"сегодня|завтра", text) and not spoken:
                raise WinnerIntentError("Укажите дату запуска: сегодня или завтра",field='time')
            hour, minute = map(int, next(iter(clocks)).split(":"))
            if spoken and not dates and not re.search(r'сегодня|завтра',text) and (hour,minute)<=(local.hour,local.minute):
                day+=timedelta(days=1)
        due = datetime.combine(day, datetime.min.time(), tzinfo=ZoneInfo(tz)).replace(hour=hour, minute=minute).astimezone(timezone.utc)
        if due <= now:
            raise WinnerIntentError("Указанное время уже прошло; запуск сейчас не подставлен")
        if due > now + timedelta(days=7):
            raise WinnerIntentError("Поставить запуск можно в пределах ближайших 7 дней")
    budget, total, budget_scope = _money(text, count)
    cabinets = set(re.findall(r"кабинет\w*\s*#?\s*(\d{8,})", text))
    if len(cabinets) > 1:
        raise WinnerIntentError("Укажите один кабинет для запуска")
    result = {"campaign_id": next(iter(kids)), "count": count,
        "due_utc": due.isoformat() if due else None, "timezone": tz, "immediate": immediate,
        "budget": budget, "ad_account": next(iter(cabinets)) if cabinets else None}
    if budget is not None:result['budget_scope']=budget_scope
    if total is not None:
        result["budget_total"] = total
    if re.search(r'\bс\s+повторами\b|\bразрешаю\s+повторы\b',text) and not re.search(r'\bбез\s+повторов\b|\bне\s+разрешаю\s+повторы\b',text):
        result['allow_repeated_creatives']=True
    return result


def parse_followup(text, previous, now=None, *, campaigns=None):
    """Fill only missing target/time from recent authenticated user commands.

    `previous` is supplied by the server, newest first. Model/assistant text is
    never accepted here. Every source used is returned for durable hash checks.
    """
    now=now or datetime.now(timezone.utc)
    current=_unquoted(str(text or '').lower().replace('ё','е'))
    _explicit_command(current)
    try:return parse_intent(text,now,campaigns=campaigns),None
    except WinnerIntentError as original:
        if original.field not in ('campaign','time'):raise
        error=original
    count=re.findall(r'\b(\d+)\s*(?:нов\w*\s+)?(?:кампани|компани)\w*',current)
    if len(set(count))!=1 or not 1<=int(count[0])<=MAX_COUNT:raise error
    # Explicit but unresolved new targets and incomplete dates need clarification,
    # rather than silently inheriting an unrelated earlier choice.
    target_hint=re.search(r'\b(?:кт|кейтаро|keitaro)\b|\b(?:на|для)\s+[a-z]{3,}',current)
    current_ids={int(v) for v in re.findall(r'(?:кейтаро|keitaro|\bкт)\s*#?\s*(\d+)',current)}
    time_hint=re.search(r'сейчас|сразу|сегодня|завтра|полноч|\b\d{1,2}:\d{2}\b|\b(?:на|в)\s+\d|'+ '|'.join(('января','февраля','марта','апреля','мая','июня','июля','августа','сентября','октября','ноября','декабря')),current)
    for source in previous:
        prior=str(source['content'])
        try:
            _explicit_command(_unquoted(prior.lower().replace('ё','е')))
        except WinnerIntentError:
            # Cancellations and topic changes form a boundary; never reach past
            # one to resurrect an older request.
            break
        adjusted=re.sub(r'\b\d+\s*((?:нов\w*\s+)?(?:кампани|компани)\w*)',lambda m:count[0]+' '+m[1],prior,flags=re.I)
        try:base=parse_intent(adjusted,now,campaigns=campaigns)
        except WinnerIntentError:continue
        if current_ids and current_ids!={base['campaign_id']}:continue
        candidate=text
        if error.field=='campaign' and not target_hint:candidate+=' КТ '+str(base['campaign_id'])
        if not time_hint:
            if base['immediate']:candidate+=' сейчас'
            else:
                when=datetime.fromisoformat(base['due_utc']).astimezone(ZoneInfo(base['timezone']))
                candidate+=f' {when:%Y-%m-%d} в {when:%H:%M} '+('МСК' if base['timezone']=='Europe/Moscow' else 'по Самаре')
        try:return parse_intent(candidate,now,campaigns=campaigns),source
        except WinnerIntentError:continue
    raise error
