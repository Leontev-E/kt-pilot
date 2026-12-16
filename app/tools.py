"""Scoped model tools. Tracker changes create drafts; explicit winner-launch commands create durable jobs."""
from __future__ import annotations

import asyncio
import re
import secrets
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Awaitable, Callable

from . import actions, analytics, db, engagement, fbtool, keitaro, landing, llm, mechanics
from . import semantics as sem
from .access import Scope

DEFAULT_METRICS = ["clicks", "conversions", "cr", "sales", "approve", "sale_revenue", "cost", "profit", "roi", "epc"]


@dataclass
class Ctx:
    scope: Scope
    user: dict
    surface: str = "group"                     # group | private | app
    conv_id: str | None = None
    actions: list[str] = field(default_factory=list)
    reports: list[str] = field(default_factory=list)
    clarify: dict | None = None
    results: list[Any] = field(default_factory=list)
    progress: Callable[[str], Awaitable[None]] | None = None
    budget: dict | None = None                 # shared with ask_with_deadline: slow tools add time to the answer
    request_text: str = ''
    request_id: int | None = None
    winner_jobs: list[str] = field(default_factory=list)
    copy_jobs: list[str] = field(default_factory=list)


PERIOD_SCHEMA = {
    "description": "Период: today, yesterday, 3d, 7d, 10d, 14d, 30d, this_month, last_month, либо объект {from, to} "
                   "с датами YYYY-MM-DD. Nd = последние N дней включая сегодня.",
    "anyOf": [{"type": "string"},
              {"type": "object", "properties": {"from": {"type": "string"}, "to": {"type": "string"}}}],
}
FILTERS_SCHEMA = {
    "type": "array", "description":
        "Фильтры. field: ключ группировки (placement, country, offer_id, campaign_id, buyer, ad_id, fb_campaign...) "
        "либо campaign_name / offer_name (поиск по части названия). op: =, !=, in, not_in, contains, not_contains, "
        ">, <, >=, <=, is_set, not_set. value: строка, число или массив.",
    "items": {"type": "object", "properties": {"field": {"type": "string"}, "op": {"type": "string"},
                                               "value": {}}, "required": ["field"]},
}


def _tool(name: str, description: str, params: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {"name": name, "description": description,
                                             "parameters": {"type": "object", "properties": params,
                                                            "required": required or []}}}


TOOLS = [
    _tool('copy_campaign', 'По прямой команде пользователя скопировать одну Facebook-кампанию по её ID со всеми адсетами '
          'и объявлениями в том же кабинете. Обычная команда включает копию; явное «на паузе» или «не запускай» оставляет '
          'на паузе. Сохраняет прежние бюджеты и правила. ID и разрешение сверяются с исходным сообщением сервера. '
          'Возвращает сохранённое задание, не обещание показов. Ответ на уточнение передавай с исходным job_id.',
          {'campaign_id':{'type':'string'},'job_id':{'type':'string'}}),
    _tool('campaign_copy_status', 'Состояние собственных заданий копирования Facebook-кампаний. Без job_id - список.',
          {'job_id':{'type':'string'}}),
    _tool('cancel_campaign_copy', 'По прямой просьбе отменить оставшуюся подготовку копии. Созданные объекты не удаляет.',
          {'job_id':{'type':'string'}},['job_id']),
    _tool('launch_winners', 'Выполнить прямое поручение: выбрать разные прибыльные креативы Keitaro и создать новые кампании по схеме 1-3-1: три адсета и по одному объявлению в каждом. '
          'сейчас или по расписанию. Цель, число, время и бюджет проверяются по исходному сообщению сервера, аргументы модели '
          'не дают разрешение. Возвращает сохранённое задание, а не начавшиеся показы. Для ответа на уточнение передай job_id.',
          {'campaign_id':{'type':'integer'},'count':{'type':'integer'},'job_id':{'type':'string'}}),
    _tool('winner_launch_status', 'Состояние собственных заданий запуска: ID, бюджет, время, уточнения и ошибки. Без job_id - список.',
          {'job_id':{'type':'string'}}),
    _tool('cancel_winner_launch', 'По прямой просьбе пользователя отменить ещё не отправленную часть задания. Созданную рекламу не меняет.',
          {'job_id':{'type':'string'}},['job_id']),
    _tool("get_report", "Отчёт Keitaro с группировкой по любым полям за период. Возвращает строки с метриками, итог "
                        "и report_id (по нему пользователь откроет отчёт в приложении).",
          {"dimensions": {"type": "array", "items": {"type": "string", "enum": list(sem.DIMENSIONS)},
                          "description": "Группировки, 0-3 штуки"},
           "period": PERIOD_SCHEMA, "filters": FILTERS_SCHEMA,
           "metrics": {"type": "array", "items": {"type": "string", "enum": list(sem.METRICS)}},
           "sort_by": {"type": "string", "enum": list(sem.METRICS)},
           "sort_dir": {"type": "string", "enum": ["desc", "asc"]},
           "limit": {"type": "integer", "description": "До 50 строк"},
           "min_clicks": {"type": "integer", "description": "Скрыть строки с меньшим числом кликов"}},
          ["dimensions", "period"]),
    _tool("list_campaigns", "Кампании Keitaro с баером, статусом и цифрами за 7 дней. Используй, чтобы найти ID "
                            "кампании по названию.",
          {"search": {"type": "string"}, "state": {"type": "string", "enum": ["active", "disabled", "all"]},
           "buyer": {"type": "string", "description": "Название группы кампаний (баер)"}}),
    _tool("get_campaign_streams", "Потоки кампании: офферы с долями и статусами, фильтры потоков.",
          {"campaign_id": {"type": "integer"}}, ["campaign_id"]),
    _tool("compare_offers", "Сравнение офферов внутри потоков кампании: CR и апрув с доверительными интервалами, EPC, "
                            "доход, вердикты (лучший, достоверно хуже, мало данных). Основа для решений о долях.",
          {"campaign_id": {"type": "integer"}, "stream_id": {"type": "integer"}, "period": PERIOD_SCHEMA},
          ["campaign_id"]),
    _tool("compare_periods", "Сравнение двух периодов: итоги, изменения в %, разложение изменения дохода на трафик, "
                             "CR, апрув и выплату; при breakdown_by лидеры роста и падения.",
          {"period": PERIOD_SCHEMA, "previous_period": PERIOD_SCHEMA, "filters": FILTERS_SCHEMA,
           "breakdown_by": {"type": "string", "enum": list(sem.DIMENSIONS)}}, ["period"]),
    _tool("find_problems", "Что требует внимания сейчас: офферы без лидов, остановка лидов, падение CR, боты, "
                           "расход без лидов.", {}),
    _tool("data_quality", "Качество данных: где не подставились макросы (плейсмент, пиксель, кампания FB).",
          {"period": PERIOD_SCHEMA}),
    _tool("conversions_log", "Последние конверсии с временем, статусом, кампанией, оффером, плейсментом.",
          {"period": PERIOD_SCHEMA, "filters": FILTERS_SCHEMA,
           "status": {"type": "string", "enum": ["lead", "sale", "rejected", "all"]},
           "limit": {"type": "integer"}}),
    _tool("fb_report", "Статистика Facebook из FBTool (расход, показы, CPM, CTR, клики по ссылке) вместе с данными "
                       "трекера по тем же объявлениям: лиды, продажи, доход, ROI по расходу FB, потеря кликов.",
          {"period": PERIOD_SCHEMA, "level": {"type": "string", "enum": list(fbtool.LEVEL_COLS)},
           "search": {"type": "string"}, "only_active": {"type": "boolean"}, "limit": {"type": "integer"}}),
    _tool("fb_accounts", "Состояние аккаунтов FB в FBTool (работает, чекпоинт, слетела сессия) и объявления с "
                         "проблемами модерации.", {}),
    _tool("fb_refresh", "Обновить данные FB из FBTool прямо сейчас. Тратит дневной лимит запросов, вызывай только "
                        "если пользователь просит свежие данные FB или данным больше 3 часов.", {}),
    _tool("fb_autopilot", "Автопилот FB по ТЗ баера: кампании под управлением, стадия каждого адсета (новый, "
                          "зацепился, ждёт апрув, к удалению), последние цифры проверки (расход FB, лиды и апрувы "
                          "Keitaro, CPL, прибыль, ROI), предложения, ждущие ответа, журнал действий и пороги правил. "
                          "Вызывай на любые вопросы про запущенные через KT Pilot кампании FB, копии, удаления, "
                          "почему что-то остановлено. refresh=true сначала проводит свежую проверку (тимлид/овнер).",
          {"refresh": {"type": "boolean"}}),
    _tool("propose_offer_split", "Черновик изменения долей офферов в потоке. Офферы без явной доли сохраняют пропорции "
                                 "и получают остаток до 100%. enabled=false выключает оффер. Применит человек кнопкой.",
          {"stream_id": {"type": "integer"},
           "changes": {"type": "array", "items": {"type": "object", "properties": {
               "offer_id": {"type": "integer"}, "share": {"type": "integer"}, "enabled": {"type": "boolean"}},
               "required": ["offer_id"]}},
           "reason": {"type": "string", "description": "Короткое основание с цифрами и периодом"}},
          ["stream_id", "changes", "reason"]),
    _tool("propose_stream_state", "Черновик: включить или выключить поток.",
          {"stream_id": {"type": "integer"}, "enabled": {"type": "boolean"}, "reason": {"type": "string"}},
          ["stream_id", "enabled", "reason"]),
    _tool("propose_campaign_state", "Черновик: включить или выключить кампанию целиком (нужно одобрение тимлида или "
                                    "овнера).",
          {"campaign_id": {"type": "integer"}, "enabled": {"type": "boolean"}, "reason": {"type": "string"}},
          ["campaign_id", "enabled", "reason"]),
    _tool("propose_fb_status", "Черновик: остановить или запустить объявление, адсет или кампанию в Facebook через "
                               "FBTool.",
          {"level": {"type": "string", "enum": ["ad", "adset", "campaign"]}, "fb_id": {"type": "string"},
           "run": {"type": "boolean", "description": "true = запустить, false = остановить"},
           "reason": {"type": "string"}}, ["level", "fb_id", "run", "reason"]),
    _tool("schedule_report", "Сохранить отчёт и присылать его по расписанию каждый день в указанное время (МСК).",
          {"title": {"type": "string"}, "dimensions": {"type": "array", "items": {"type": "string",
                                                                                "enum": list(sem.DIMENSIONS)}},
           "period": PERIOD_SCHEMA, "filters": FILTERS_SCHEMA, "sort_by": {"type": "string"},
           "time": {"type": "string", "description": "HH:MM по Москве"},
           "where": {"type": "string", "enum": ["group", "private"]}}, ["title", "dimensions", "period", "time"]),
    _tool("offer_engagement", "Поведение посетителей на офферах по данным пикселя: время на странице (sub_id_15), в том "
                              "числе отдельно у оставивших заявку (time_on_page.ordered) и у апрувов (time_on_page.approved), "
                              "досмотр видео (среднее время просмотра, средний % досмотра, доля дошедших до 25/50/75/95%), "
                              "включили звук, увидели форму, ушли на домонетку, плюс клики, CR и продажи. Фильтр по офферам "
                              "и/или по кампаниям Keitaro (campaign_ids): с кампанией есть ещё итог по всем её офферам "
                              "(all_offers_time_on_page). offer_ids и campaign_ids вместе - это оффер внутри кампании; если "
                              "спрашивают про оффер и отдельно про кампанию, вызови инструмент дважды. "
                              "Для VSL-офферов и для любых офферов.",
          {"offer_ids": {"type": "array", "items": {"type": "integer"}},
           "campaign_ids": {"type": "array", "items": {"type": "integer"}, "description": "ID кампаний Keitaro"},
           "search": {"type": "string",
           "description": "Часть названия оффера"}, "vsl_only": {"type": "boolean", "description": "Только офферы с vsl/видео в названии"},
           "period": PERIOD_SCHEMA, "limit": {"type": "integer", "description": "До 25 офферов, по убыванию кликов"}}),
    _tool("offer_page", "Что на лендинге оффера (файлы в трекере): тип страницы (vsl, video_prelander, product, chat, quiz, "
                        "prelander, domonetka) и playbook этого типа (как продаёт, что нельзя трогать, рычаги, метрики), "
                        "заголовок, подзаголовки, видимый текст, отзывы, видео, форма и её поля, таймер, остаток, скидка, "
                        "гарантия, эксперт, картинки; для VSL секунда появления оффера и длина ролика.",
          {"offer_id": {"type": "integer"}}, ["offer_id"]),
    _tool("save_offer_note", "Запомнить уточнение команды о странице оффера (как на самом деле работает механика, что "
                             "проверено руками), например «на 10438 закрытие видео сразу открывает форму». Вызывай, когда "
                             "баер поправляет разбор страницы или сообщает факт о ней. Уточнения видны в offer_page как "
                             "team_notes и важнее автоматического разбора.",
          {"offer_id": {"type": "integer"}, "note": {"type": "string", "description": "Факт одним-двумя предложениями"}},
          ["offer_id", "note"]),
    _tool("similar_offers", "Похожие офферы (тот же товар, иначе то же гео) с CR, продажами и апрувом за период: какие "
                            "конвертят лучше выбранного. Для разбора «почему плохой конверт».",
          {"offer_id": {"type": "integer"}, "period": PERIOD_SCHEMA}, ["offer_id"]),
    _tool("offer_streams", "Потоки кампаний, где оффер получал трафик: кампания, поток, текущая доля оффера. Для "
                           "предложения добавить копию оффера сплитом.",
          {"offer_id": {"type": "integer"}, "period": PERIOD_SCHEMA}, ["offer_id"]),
    _tool("propose_offer_copy", "Черновик: копия оффера в трекере с улучшенным ТЕКСТОМ страницы (оригинал не меняется). "
                                "Устройство страницы (блоки, кнопки, формы, стили, видимость, порядок) редактор не меняет; "
                                "для VSL можно отдельно сдвинуть момент появления оффера для A/B-теста. Выдуманные отзывы, "
                                "цифры и медицинские обещания не добавляются. Копию создаст человек кнопкой.",
          {"offer_id": {"type": "integer"},
           "goals": {"type": "array", "items": {"type": "string"},
                     "description": "Что улучшить текстом, по итогам разбора: например «заголовок про боль покупателя», "
                                    "«призыв включить звук понятнее», «подпись кнопки заказа конкретнее»"},
           "reason": {"type": "string", "description": "Короткое основание с цифрами"},
           "vsl_reveal_sec": {"type": "integer", "description": "Только для VSL и только как A/B-тест: новая секунда ролика, "
                              "на которой всплывёт окно оффера (раньше текущей). Ставь, если до текущего момента оффера "
                              "доживает мало зрителей и данных достаточно"}},
          ["offer_id", "goals", "reason"]),
    _tool("ask_user", "Уточнить у пользователя, если без ответа нельзя продолжить (например, какую из кампаний "
                      "менять). Даёт кнопки с вариантами. После вызова ход заканчивается.",
          {"question": {"type": "string"}, "options": {"type": "array", "items": {"type": "string"}}},
          ["question", "options"]),
]

FB_TOOLS = {"fb_report", "fb_accounts", "fb_refresh", "propose_fb_status"}


def tool_list() -> list[dict]:
    """Tools offered to the model: FB tools only where FBTool is connected, the autopilot only with the bridge."""
    from . import bridge
    hidden = set() if fbtool.enabled() else set(FB_TOOLS)
    if not bridge.enabled():
        hidden.add("fb_autopilot")
        hidden.update({'launch_winners','winner_launch_status','cancel_winner_launch'})
        hidden.update({'copy_campaign','campaign_copy_status','cancel_campaign_copy'})
    return [t for t in TOOLS if t["function"]["name"] not in hidden]


TOOL_LABELS = {
    'copy_campaign':'Копирую кампанию Facebook','campaign_copy_status':'Проверяю копирование кампании',
    'cancel_campaign_copy':'Отменяю оставшуюся подготовку копии',
    "get_report": "Строю отчёт", "list_campaigns": "Ищу кампании", "get_campaign_streams": "Смотрю потоки",
    "compare_offers": "Сравниваю офферы", "compare_periods": "Сравниваю периоды", "find_problems": "Ищу проблемы",
    "data_quality": "Проверяю качество данных", "conversions_log": "Смотрю конверсии",
    "fb_report": "Смотрю статистику FB", "fb_accounts": "Проверяю аккаунты FB", "fb_refresh": "Обновляю данные FB",
    "fb_autopilot": "Смотрю автопилот FB",
    'launch_winners':'Сохраняю поручение запуска','winner_launch_status':'Проверяю запуск из ИИ',
    'cancel_winner_launch':'Отменяю неотправленную часть запуска',
    "propose_offer_split": "Готовлю изменение долей", "propose_stream_state": "Готовлю изменение потока",
    "propose_campaign_state": "Готовлю изменение кампании", "propose_fb_status": "Готовлю изменение в FB",
    "schedule_report": "Сохраняю отчёт", "ask_user": "Уточняю",
    "offer_engagement": "Смотрю поведение на офферах", "offer_page": "Изучаю лендинг оффера",
    "similar_offers": "Ищу похожие офферы", "offer_streams": "Ищу потоки оффера",
    "propose_offer_copy": "Готовлю улучшенную копию оффера", "save_offer_note": "Запоминаю уточнение о странице",
}
SLOW_TOOLS = {"propose_offer_copy": 240, "offer_page": 150}   # offer_page reads the player scripts once per page version


def save_report(user_id: int, title: str, spec: dict, saved: bool = False, schedule: str | None = None) -> str:
    rid = secrets.token_hex(4)
    db.exe("INSERT INTO reports(id, user_id, title, spec, created_at, saved, schedule) VALUES (?, ?, ?, ?, ?, ?, ?)",
           (rid, user_id, title, db.jdump(spec), db.now(), 1 if saved else 0, schedule))
    return rid


def _slim_rows(rows: list[dict], dims: list[str], metrics: list[str]) -> list[dict]:
    out = []
    for r in rows:
        o = {}
        for d in dims:
            o[d] = r.get(d + "_label")
            if r.get(d) not in (None, "") and str(r.get(d)) != o[d]:
                o[d + "_raw"] = r.get(d)
        for m in metrics:
            if r.get(m) is not None:
                o[m] = r[m]
        if r.get("few_data"):
            o["few_data"] = True       # fewer clicks than the data threshold: not for comparisons or actions
        out.append(o)
    return out


async def run(ctx: Ctx, name: str, args: dict) -> dict:
    if name in SLOW_TOOLS and ctx.budget is not None:
        ctx.budget["extra"] = max(ctx.budget.get("extra", 0), SLOW_TOOLS[name])
    try:
        return await asyncio.wait_for(_dispatch(ctx, name, args or {}), timeout=SLOW_TOOLS.get(name, 90))
    except actions.ActionError as e:
        return {"error": str(e)}
    except landing.LandingError as e:
        return {"error": str(e)}
    except llm.LLMError as e:
        return {"error": f"ИИ-редактор: {e}"}
    except keitaro.KeitaroError as e:
        return {"error": f"Трекер: {e}"}
    except fbtool.FBToolError as e:
        return {"error": f"FBTool: {e}"}
    except asyncio.TimeoutError:
        return {"error": f"Инструмент не успел ответить за {SLOW_TOOLS.get(name, 90)} секунд"}
    except ValueError as e:
        from . import winner_launches,campaign_copies
        if isinstance(e,(winner_launches.WinnerError,campaign_copies.CopyError)):return {'error':str(e)}
        raise


async def _dispatch(ctx: Ctx, name: str, a: dict) -> dict:
    sc = ctx.scope
    if name in ('copy_campaign','campaign_copy_status','cancel_campaign_copy'):
        from . import campaign_copies as C
        if name=='copy_campaign':
            result=await C.submit(ctx,a)
        elif name=='campaign_copy_status':
            if not a.get('job_id'):return {'jobs':C.list_for(sc.user_id)}
            result=C.public(sc.user_id,a['job_id'])
        else:
            from . import winner_launches as W
            W._verified_message(ctx)
            text=ctx.request_text.lower()
            if not re.search(r'^\s*(?:пожалуйста[, ]+)?отмени(?:те)?\b',text) or re.search(r'\bне\b|пример|как\s',text):
                raise C.CopyError('Отмена требует прямого поручения пользователя')
            result=await C.cancel(sc.user_id,a['job_id'])
        if result['id'] not in ctx.copy_jobs:ctx.copy_jobs.append(result['id'])
        return result
    if name in ('launch_winners','winner_launch_status','cancel_winner_launch'):
        from . import winner_launches as W
        if name=='launch_winners':
            result=await W.submit(ctx,a)
            if result['id'] not in ctx.winner_jobs:ctx.winner_jobs.append(result['id'])
            return result
        if name=='winner_launch_status':
            if a.get('job_id'):
                result=W.public(sc.user_id,a['job_id'])
                if result['id'] not in ctx.winner_jobs:ctx.winner_jobs.append(result['id'])
                return result
            return {'jobs':W.list_for(sc.user_id)}
        W._verified_message(ctx)
        if not re.search(r'\b(?:отмени|отмените)\b',ctx.request_text.lower()) or re.search(r'\bне\s+отмени|пример|как\s',ctx.request_text.lower()):
            raise W.WinnerError('Отмена требует прямого поручения пользователя')
        return await W.cancel(sc.user_id,a['job_id'])
    if name == "get_report":
        dims = [d for d in (a.get("dimensions") or []) if d in sem.DIMENSIONS][:3]
        metrics = [m for m in (a.get("metrics") or DEFAULT_METRICS) if m in sem.METRICS]
        if "clicks" not in metrics:
            metrics.insert(0, "clicks")
        limit = max(1, min(int(a.get("limit") or 20), 50))
        res = await analytics.run_report(sc, dims, a.get("period") or "7d", a.get("filters"),
                                         a.get("sort_by") or "clicks", a.get("sort_dir") or "desc", limit,
                                         int(a.get("min_clicks") or 0))
        spec = {"dims": dims, "period": a.get("period") or "7d", "filters": a.get("filters") or [],
                "metrics": metrics, "sort_by": a.get("sort_by") or "clicks", "sort_dir": a.get("sort_dir") or "desc"}
        title = " × ".join(sem.DIMENSIONS[d][1] for d in dims) or "Итоги"
        rid = save_report(sc.user_id, title, spec)
        ctx.reports.append(rid)
        out = {"report_id": rid, "period": res["period"], "rows": _slim_rows(res["rows"], dims, metrics),
               "total": {m: res["total"].get(m) for m in metrics}, "rows_in_tracker": res["row_count"],
               "truncated": res["truncated"], "notes": res["notes"]}
        if res.get("comparison_warnings"):
            out["comparison_warnings"] = res["comparison_warnings"]
        return out

    if name == "list_campaigns":
        cmap = await keitaro.campaign_map()
        groups = await keitaro.group_names()
        t = sem.today()
        stats = {r.get("campaign_id"): analytics.derive(r) for r in (await keitaro.report(
            ["campaign_id"], t - timedelta(days=6), t, sc.report_filters(), limit=1000)).get("rows", [])}
        search = str(a.get("search") or "").lower()
        state = a.get("state") or "active"
        buyer = str(a.get("buyer") or "").lower()
        out = []
        for c in cmap.values():
            if not sc.allows_group(c.get("group_id")):
                continue
            if state != "all" and c.get("state") != state:
                continue
            gname = groups.get(int(c.get("group_id") or 0), "Без группы")
            if search and search not in c.get("name", "").lower() and search != str(c["id"]):
                continue
            if buyer and buyer not in gname.lower():
                continue
            s = stats.get(c["id"]) or stats.get(str(c["id"])) or {}
            out.append({"id": c["id"], "name": c.get("name"), "buyer": gname, "state": c.get("state"),
                        "clicks_7d": int(s.get("clicks") or 0), "conversions_7d": int(s.get("conversions") or 0),
                        "sales_7d": int(s.get("sales") or 0), "revenue_7d": s.get("sale_revenue"),
                        "cost_7d": s.get("cost"), "profit_7d": s.get("profit")})
        out.sort(key=lambda x: -x["clicks_7d"])
        return {"campaigns": out[:60], "count": len(out)}

    if name == "get_campaign_streams":
        cmap = await keitaro.campaign_map()
        c = cmap.get(int(a["campaign_id"]))
        if not c:
            return {"error": "Кампания не найдена"}
        if not sc.allows_group(c.get("group_id")):
            return {"error": "Кампания не в вашей зоне доступа"}
        omap = await keitaro.offer_map()
        streams = await keitaro.streams(int(a["campaign_id"]), fresh=True)
        out = []
        for s in streams or []:
            out.append({
                "stream_id": s["id"], "name": s.get("name"), "type": s.get("type"), "state": s.get("state"),
                "position": s.get("position"), "weight": s.get("weight"),
                "offers": [{"offer_id": o["offer_id"], "name": omap.get(int(o["offer_id"]), {}).get("name"),
                            "network": omap.get(int(o["offer_id"]), {}).get("network_name"),
                            "share": o.get("share"), "state": o.get("state")}
                           for o in (s.get("offers") or []) if o.get("state") == "active" or o.get("share")],
                "disabled_offers": sum(1 for o in (s.get("offers") or []) if o.get("state") != "active"),
                "filters": [_filter_summary(f) for f in (s.get("filters") or [])],
            })
        return {"campaign": {"id": c["id"], "name": c.get("name"), "state": c.get("state")}, "streams": out}

    if name == "compare_offers":
        res = await analytics.compare_offers(sc, int(a["campaign_id"]), a.get("period") or "7d", a.get("stream_id"))
        for s in res.get("streams", []):
            s["offers"] = [o for o in s["offers"] if o["state"] == "active" or o["clicks"] > 0]
        return res

    if name == "compare_periods":
        return await analytics.compare_periods(sc, a.get("period") or "yesterday", a.get("previous_period"),
                                               a.get("filters"), a.get("breakdown_by"))

    if name == "find_problems":
        probs = await analytics.find_problems(sc)
        if fbtool.enabled():
            ov = fbtool.account_overview()
            for i in ov["ad_issues"][:10]:
                probs.append({"kind": "fb_ad_issue", "severity": "warn",
                              "title": f"FB: {i['name']} ({i['effective_status']})",
                              "text": f"{i.get('campaign_name')} / {i.get('adset_name')}, кабинет {i.get('ad_account_name')}"})
        return {"problems": probs[:25], "count": len(probs)}

    if name == "data_quality":
        return await analytics.data_quality(sc, a.get("period") or "7d")

    if name == "conversions_log":
        f, to, _ = sem.period_range(a.get("period") or "today")
        kf, _ = await analytics.build_filters(sc, a.get("filters"))
        st = a.get("status") or "all"
        if st != "all":
            kf.append({"name": "status", "operator": "EQUALS", "expression": st})
        rows = await keitaro.conversions_log(f, to, kf, limit=max(1, min(int(a.get("limit") or 30), 50)))
        for r in rows:
            r["sub_id_3"] = sem.human_value("placement", r.get("sub_id_3"))
        by_status: dict[str, int] = {}
        for r in rows:
            by_status[r.get("status")] = by_status.get(r.get("status"), 0) + 1
        return {"rows": rows, "by_status_in_sample": by_status}

    if name == "fb_autopilot":
        from . import autopilot, bridge
        if not bridge.enabled():
            return {"error": "Автопилот FB не подключён"}
        fresh = None
        if a.get("refresh"):
            if not sc.can_approve:
                return {"error": "Свежую проверку запускает тимлид или овнер"}
            try:
                fresh = await autopilot.check()
            except bridge.BridgeError as e:
                return {"error": f"Проверка не удалась: {e}"}
        ov = autopilot.overview()
        last = {}
        for j in reversed(ov["checks"]):
            last[j["adset_id"]] = {k: j.get(k) for k in ("ts", "spend", "leads_fb", "leads", "cpl", "sales", "revenue",
                                                        "profit", "roi", "status", "proposed")}
        return {
            "enabled": ov["enabled"], "last_check_at": ov["last_check_at"], "fresh_check": fresh,
            "rules": ov["rules"], "daily_jobs_last_run": ov["jobs"],
            "campaigns": [{k: c.get(k) for k in ("campaign_id", "name", "ad_account", "keitaro_campaign_id",
                                                 "managed", "dup_enabled", "copies_per_day", "stopped_reason")}
                          for c in ov["campaigns"]],
            "adsets": [{"adset_id": s["adset_id"], "name": s["name"], "campaign_id": s["campaign_id"],
                        "stage": s["stage"], "is_copy": bool(s["is_copy"]), "copy_number": s["copy_number"],
                        "copy_verdict": s["copy_verdict"], "unprofitable_streak": s["unprofitable_streak"],
                        "test_copies": s["test_copies"], "ad_paused_at": s["ad_paused_at"],
                        "last": last.get(s["adset_id"])} for s in ov["adsets"]],
            "waiting_for_answer": [{"rule": p["rule"], "action": p["action"], "reason": p["reason"],
                                    "created_at": p["created_at"]} for p in ov["proposals"] if p["status"] == "pending"],
            "journal": [{k: j.get(k) for k in ("ts", "event", "adset_name", "proposed", "reply", "executed", "reason",
                                               "error")} for j in ov["journal"][:25]],
            "note": "Решения по ТЗ считаются по лидам Keitaro, расход и статусы из FB. Действия, кроме 00:00 и копий "
                    "по включённому дублированию, требуют ответа человека кнопкой.",
        }

    if name == "fb_report":
        if not fbtool.enabled():
            return {"error": "FBTool не подключён"}
        res = await fbtool.report(sc, a.get("period") or "7d", a.get("level") or "campaign",
                                  a.get("search") or "", bool(a.get("only_active")),
                                  max(1, min(int(a.get("limit") or 20), 50)))
        return res

    if name == "fb_accounts":
        if not fbtool.enabled():
            return {"error": "FBTool не подключён"}
        ov = fbtool.account_overview()
        ov["accounts"] = [{"name": x["name"], "status": x["status_label"]} for x in ov["accounts"]]
        return ov

    if name == "fb_refresh":
        if not fbtool.enabled():
            return {"error": "FBTool не подключён"}
        if not sc.can_write:
            return {"error": "Обновление FB доступно баерам, тимлидам и овнеру"}
        return await fbtool.refresh()

    if name == "propose_offer_split":
        act = await actions.plan_stream_offers(sc, int(a["stream_id"]), a.get("changes") or [], a.get("reason") or "",
                                               ctx.conv_id)
        ctx.actions.append(act["id"])
        return {"action_id": act["id"], "preview": await actions.describe(act),
                "note": "Черновик создан. Пользователь увидит кнопки «Применить» и «Отмена»."}

    if name == "propose_stream_state":
        act = await actions.plan_stream_state(sc, int(a["stream_id"]), bool(a["enabled"]), a.get("reason") or "",
                                              ctx.conv_id)
        ctx.actions.append(act["id"])
        return {"action_id": act["id"], "preview": await actions.describe(act)}

    if name == "propose_campaign_state":
        act = await actions.plan_campaign_state(sc, int(a["campaign_id"]), bool(a["enabled"]),
                                                a.get("reason") or "", ctx.conv_id)
        ctx.actions.append(act["id"])
        return {"action_id": act["id"], "preview": await actions.describe(act),
                "note": "Выключение кампании целиком требует одобрения тимлида или овнера."}

    if name == "propose_fb_status":
        act = await actions.plan_fb_status(sc, a["level"], str(a["fb_id"]), bool(a["run"]), a.get("reason") or "",
                                           ctx.conv_id)
        ctx.actions.append(act["id"])
        return {"action_id": act["id"], "preview": await actions.describe(act)}

    if name == "schedule_report":
        tm = str(a.get("time") or "10:00").strip()
        try:
            hh, mm = (int(x) for x in tm.split(":")[:2])
            assert 0 <= hh < 24 and 0 <= mm < 60
        except (ValueError, AssertionError):
            return {"error": "Время нужно в формате ЧЧ:ММ"}
        spec = {"dims": [d for d in (a.get("dimensions") or []) if d in sem.DIMENSIONS][:3],
                "period": a.get("period") or "yesterday", "filters": a.get("filters") or [],
                "metrics": DEFAULT_METRICS, "sort_by": a.get("sort_by") or "clicks", "sort_dir": "desc",
                "where": a.get("where") or ("private" if ctx.surface == "private" else "group")}
        rid = save_report(sc.user_id, a.get("title") or "Отчёт", spec, saved=True, schedule=f"{hh:02d}:{mm:02d}")
        ctx.reports.append(rid)
        return {"report_id": rid, "schedule": f"каждый день в {hh:02d}:{mm:02d} МСК",
                "where": "в группу" if spec["where"] == "group" else "в личные сообщения"}

    if name == "offer_engagement":
        return await engagement.offers(sc, a.get("period") or "7d", a.get("offer_ids"), a.get("search") or "",
                                       bool(a.get("vsl_only")), int(a.get("limit") or 10), a.get("campaign_ids"))

    if name == "offer_page":
        if not sc.all and not await actions.offer_owner_group(sc, int(a["offer_id"])):
            return {"error": "По этому офферу нет трафика в ваших кампаниях за 30 дней: страница недоступна"}
        return await landing.page(int(a["offer_id"]))

    if name == "save_offer_note":
        if not sc.can_write:
            return {"error": "У вашей роли нет прав сохранять уточнения"}
        if not sc.all and not await actions.offer_owner_group(sc, int(a["offer_id"])):
            return {"error": "По этому офферу нет трафика в ваших кампаниях за 30 дней"}
        try:
            return mechanics.add_team_note(int(a["offer_id"]), str(a.get("note") or ""), sc.user_id)
        except ValueError as e:
            return {"error": str(e)}

    if name == "similar_offers":
        return await landing.similar(sc, int(a["offer_id"]), a.get("period") or "30d")

    if name == "offer_streams":
        return {"streams": await landing.offer_streams(sc, int(a["offer_id"]), a.get("period") or "14d")}

    if name == "propose_offer_copy":
        if not sc.can_write:
            return {"error": "У вашей роли нет прав на изменения"}
        reveal = a.get("vsl_reveal_sec")
        oid = int(a["offer_id"])
        if reveal and await landing.page_type(oid) == "vsl":     # non-VSL pages get a precise error from draft_edits
            # the data rule is checked here, not left to the model (it once called 85 viewers «enough»)
            need = engagement.min_viewers()
            eng = await engagement.offers(sc, "30d", offer_ids=[oid])
            viewers = next((int(o["video"].get("viewers") or 0) for o in eng.get("offers") or [] if o["offer_id"] == oid), 0)
            if viewers < need:
                return {"error": f"Мало данных для теста момента оффера: {viewers} зрителей с данными о видео за 30 дней, "
                                 f"нужно от {need}. Правки текста можно сделать без vsl_reveal_sec."}
        if ctx.progress:
            await ctx.progress("ИИ-редактор готовит правки страницы (до пары минут)")
        draft = await landing.draft_edits(int(a["offer_id"]), [str(g) for g in a.get("goals") or []], sc.user_id,
                                          int(reveal) if reveal else None)
        act = await actions.plan_offer_copy(sc, int(a["offer_id"]), draft, a.get("reason") or "", ctx.conv_id)
        ctx.actions.append(act["id"])
        return {"action_id": act["id"], "preview": await actions.describe(act), "skipped": draft["problems"],
                "note": "Черновик создан. После «Применить» в трекере появится копия оффера с правками, оригинал не меняется. "
                        "Номер новой копии бот сообщит сам и спросит про сплит."}

    if name == "ask_user":
        opts = [str(o)[:500] for o in (a.get("options") or [])][:6]
        ctx.clarify = {"question": str(a.get("question") or "Уточните, пожалуйста")[:500], "options": opts}
        return {"ok": True}

    return {"error": f"Неизвестный инструмент {name}"}


def _filter_summary(f: dict) -> dict:
    payload = f.get("payload")
    if isinstance(payload, list):
        vals = payload if len(payload) <= 6 else payload[:4] + [f"… всего {len(payload)}"]
    else:
        vals = payload
    return {"name": f.get("name"), "mode": f.get("mode"), "values": vals}
