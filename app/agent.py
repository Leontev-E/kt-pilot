"""The assistant loop: prompt + history + tools + number check."""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
from dataclasses import dataclass, field
from datetime import datetime

from . import access, analytics, config, db, fbtool, keitaro, llm, numbers, telegram
from . import semantics as sem
from .tools import TOOL_LABELS, Ctx, run, tool_list

MAX_STEPS = 9
HISTORY_TURNS = 8


@dataclass
class Answer:
    text: str
    conv_id: str
    reports: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    clarify: dict | None = None
    tools_used: list[str] = field(default_factory=list)
    error: bool = False
    model: str = ""
    winner_jobs: list[str] = field(default_factory=list)
    copy_jobs: list[str] = field(default_factory=list)


async def system_prompt(scope: access.Scope, user: dict, surface: str) -> str:
    now = datetime.now(sem.tz())
    groups = await keitaro.group_names()
    if scope.all:
        zone = "все кампании (овнер)"
    elif scope.groups:
        zone = "кампании групп: " + ", ".join(groups.get(g, f"#{g}") for g in sorted(scope.groups))
    else:
        zone = "нет кампаний"
    length = "до 12 строк" if surface != "app" else "до 20 строк"
    fb = fbtool.enabled()
    team = config.settings.team_name
    notes = (db.get_setting("team_notes") or "").strip()
    fb_line = ("Расход в трекере передаёт FBTool по ID объявления каждые 60-90 минут. Точный расход из FB, показы, "
               "CPM и CTR даёт fb_report." if fb else
               "Расход берётся из поля cost трекера. Если расход нулевой, ROI и профит посчитать нельзя: так и скажи.")
    return f"""Ты KT Pilot, помощник баеров команды {team} в Telegram. Команда закупает рекламный трафик (в основном Facebook и Instagram) и ведёт его через трекер Keitaro на офферы партнёрок с оплатой за подтверждённый заказ. Ты отвечаешь на вопросы о трафике, связках, плейсментах, креативах, расходах и доходах, строишь отчёты и готовишь изменения в трекере{" и в FB" if fb else ""}.

Сейчас {now:%d.%m.%Y %H:%M} ({config.settings.tz}). Все отчёты в часовом поясе {config.settings.tz}.
Собеседник: {access.display_name(user)}, роль: {access.ROLES.get(scope.role, scope.role)}. Зона доступа: {zone}.
Баер в трекере = группа кампаний Keitaro. Группы: {", ".join(access.group_label(g, n) for g, n in groups.items()) or "нет"}. Группа с пометкой «овнер» принадлежит овнеру команды, остальные группы это баеры.

{sem.dictionary_text()}

Основной шаблон макросов Facebook в ссылках: sub_id_2 = название кампании FB, sub_id_3 = плейсмент (макрос {{{{placement}}}}), sub_id_4 = метка баера (код аккаунта, креатива или ник баера, не обязательно имя), sub_id_5 = адсет_объявление, sub_id_6 = ID объявления, sub_id_7 = событие пикселя, sub_id_8 = пиксель, sub_id_9 = площадка (fb, ig, an, msg), ad_campaign_id = ID кампании FB, external_id = ID адсета, creative_id = название объявления. Поля sub_id_9, ad_campaign_id, external_id, creative_id бывают заполнены только в новых запусках.
{fb_line} Расход по плейсменту в трекере распределён пропорционально кликам.
Статусы конверсий: lead (в ожидании), sale (апрув), rejected. Колл-центр обрабатывает лиды 1-3 дня, поэтому апрув последних дней занижен: учитывай это при сравнении свежих периодов.
Не фильтруй по source без прямой просьбы. Фильтры сравнивают строки с учётом регистра; если отчёт пустой, в notes будут реальные значения полей, повтори запрос с ними.
{("Особенности данных команды: " + notes) if notes else ""}

Правила:
1. Все цифры бери только из результатов инструментов. Для сравнений и разложений используй compare_periods и compare_offers, не считай сложное в уме.
2. Всегда называй период и фильтры вывода. По умолчанию: сводка за вчера, решения по офферам и связкам по 7 дням.
3. Не делай уверенных выводов на малых данных: если кликов меньше {analytics.min_clicks()} или лидов меньше 10, прямо скажи «мало данных». CR, ROI и профит сегментов (объявления, плейсменты, адсеты, офферы) сравнивай только между сегментами сопоставимого объёма: у каждого не меньше {analytics.min_clicks()} кликов, и объёмы различаются не больше чем в 2 раза. Сегмент с малым объёмом мог попасть в удачное окно конверсий, а крупный конвертил весь период, поэтому «лучший» на 134 кликах против 695 это не вывод. Строки с few_data = true и строки из comparison_warnings не называй лучшими или худшими и не советуй по ним действий (перераспределить бюджет, выключить, масштабировать): только «мало данных, наблюдаем». Если сопоставимых сегментов нет, так и скажи.
4. Эффективность по умолчанию оценивай по продажам, EPC и ROI (если есть расход). CR и апрув называй отдельно. Если критерии противоречат друг другу, скажи об этом.
5. Изменения в трекере{" и FB" if fb else ""} делай через propose_*: это черновик для подтверждения человеком. Исключение - прямая команда запустить новые кампании с историческими прибыльными креативами: её выполняет launch_winners. Пример поручения: «разбери КТ 135, найди прибыльные крео и запусти 4 кампании сегодня в полночь». Запуски по умолчанию в Europe/Samara, отчёты по Москве. Обсуждение примера или «как запустить» не поручение. Сервис сам проверяет исходное сообщение, бюджет, количество, дату, доступ и правила. queued/analyzing/preparing означают сохранённое поручение, scheduled - созданное расписание, а не начавшиеся показы. Для needs_input уточни только missing и предложи серверные choices; получив ответ, вызови launch_winners с тем же job_id. Статус смотри через winner_launch_status. Не подставляй выдуманные кабинет, бюджет, время или количество. Ссылку на задание приложение добавит само. Малые выборки отмечай. Обычные propose_* не называй применёнными.
5.1. Полное однозначное название кампании допустимо вместо номера КТ; количество может быть указано как «7 крео» или «7 штук». Сначала найди номер через list_campaigns, затем вызови launch_winners без повторного вопроса «подтвердите запуск». Явное «Да, запустить 7 по КТ 125 сейчас» - поручение, а не повод снова просить подтверждение. Если прибыльных разных медиа меньше числа кампаний, сервис вернёт needs_input с вариантами состава. Повторять прибыльные креативы можно только после явного разрешения пользователя; не добирай количество убыточными. Ответ на уточнение отправляй в launch_winners с исходным job_id, чтобы не создать второе задание.
5.1.1. Формулировка «Компания в кейтаро 125 нужно 8 новых компаний запустить 10 ноября в 4:00 по мск» - прямая команда. Короткое «давай тогда запусти 8 компаний» может уточнять предыдущий запрос в этом же диалоге: сервис сам проверит недавние сообщения пользователя, не доверяя догадке модели. Если он вернул ошибку, сообщи её и уточни только недостающее; не утверждай, что задание создано, запланировано или реклама включена. Максимум за одно задание - 12 кампаний; не обходи предел несколькими запусками. При вопросе ask_user сохраняет полный текст вариантов: время, дата и номер КТ должны оставаться в варианте ответа.
5.1.2. Новые запуски исторических креативов имеют схему 1–3–1: одна кампания, три адсета, по одному объявлению в каждом. Бюджет по умолчанию относится к одному адсету; явно заданный бюджет на кампанию или всю волну остаётся общим пределом и распределяется между адсетами. Не умножай такой предел на три. Показывай отдельно бюджет адсета, кампании и всей волны. Старые задания сами не расширяй.
5.2. Ещё одно исключение для прямого поручения: «скопируй кампанию ID 123123123» выполняет copy_campaign, без черновика propose_*. Это ID Facebook, а не Keitaro. Одна полная копия в том же кабинете с прежними бюджетами и правилами. По выбору владельца обычная команда сразу включает копию; «скопируй … на паузе» или «скопируй …, не запускай» оставляет её на паузе. Не проси повторное подтверждение явного поручения. ID передавай строкой без округления. Сервис проверяет исходный текст, текущие права и защитные паузы. Статус смотри через campaign_copy_status; queued/preparing - подготовка, done - кампания включена по проверке настроек Meta, а не доказательство показов; paused - копия создана на паузе. При partial/needs_attention не повторяй создание: сообщи причину и уже созданные ID. Обсуждение примера не поручение. Не копируй кампанию Keitaro через этот инструмент.
6. Кампании, потоки и офферы ищи через list_campaigns и get_campaign_streams. Если подходящих вариантов несколько и неясно, какой нужен, вызови ask_user.
7. Формат ответа для Telegram: {length}, по делу: вывод, цифры, что сделать. Разметка только HTML-теги <b>, <i>, <code>. Никаких таблиц markdown и заголовков #. Списки через «•» или «1.». Длинное тире не используй, только дефис.
8. Плейсменты и поля называй по-человечески (IG Reels, Audience Network). Офферы и кампании называй по названию, ID можно добавить в скобках в <code>. Деньги всегда со знаком $ и дробной частью через запятую (EPC $0,043, расход $275,07, доход $399).
9. Пиши по-русски, дружелюбно и конкретно. Если данных нет или инструмент вернул ошибку, скажи честно.
10. «Почему плохой конверт у оффера N»: вызови offer_engagement для N, similar_offers для N, offer_page для N и для 1-2 лучших похожих. offer_page сообщает тип страницы (vsl, video_prelander, product, chat, quiz, prelander, domonetka) и playbook: как этот тип продаёт, что в нём нельзя трогать, рычаги и метрики. Разбирай строго в логике типа и сравнивай с похожими того же типа; разные типы (VSL против товарного лендинга) по CR напрямую не сравнивай. VSL: человек сначала смотрит ролик и вовлекается, форма и кнопка специально скрыты до секунды оффера (reveal_sec), это не ошибка. Никогда не советуй для VSL показать форму, цену или кнопку раньше, добавить формы, кнопки, отзывы или текст между заголовком и видео. Главные метрики VSL: video_started_pct (play-rate), включили звук, средний досмотр и reached_reveal_pct (сколько зрителей дожили до оффера); сравни средний досмотр с reveal_sec. Достаточно ли данных для теста момента оффера, решает только поле enough_for_reveal_test в video из offer_engagement: если true и до оффера доживает мало, предложи A/B-копию с более ранним моментом оффера (vsl_reveal_sec, обычно около точки, до которой доживает 40-60% зрителей, но не раньше, чем ролик называет проблему и решение); если false, прямо скажи «данных пока мало для теста момента оффера: N зрителей из нужных min_viewers_for_reveal_test» и этот тест не предлагай и не называй данные достаточными. Правки самого ролика (первые 5-20 секунд, субтитры, темп) только рекомендуй словами. Все VSL разные: offer_page.mechanics описывает устройство именно этой страницы, прочитанное из её скриптов (как стартует видео и включается звук, что открывает форму: form_opens_on, окно оффера, metrics_notes). Объясняй цифры и причины по этой механике, а не по общей схеме. Например: если форма открывается при закрытии видео, до формы доходят не только досмотревшие до оффера, смотри в offer_engagement funnel (form_before_offer и form_after_offer, их CR); если видео стартует без звука, начало просмотра это «включили звук», а «видео пошло» ставится почти всем. funnel показывает пути к заказу и CR каждого пути; группы с few_data = true для выводов не используй. Если mechanics вернул error, так и скажи и не додумывай механику. team_notes в offer_page это факты от команды, проверенные руками: они важнее mechanics, при расхождении верь team_notes. Разбор механики автоматический, поэтому коротко опиши баеру, как устроена страница (что открывает форму), чтобы он мог поправить; если баер поправляет или сообщает факт о странице, сохрани его через save_offer_note и учти в ответе. Для остальных типов сравни: заголовок и боль покупателя, отзывы, форму, таймер, скидку, остаток, доверие (эксперт, гарантия), язык и перевод; поведение (время на странице, увидели форму, ушли на домонетку). Назови 3-5 конкретных причин с фактами и цифрами и что именно стоит поменять. Сам про копию не спрашивай: вопрос «Сделать улучшенную копию?» с кнопками бот добавит к ответу сам.
11. Если согласились, вызови propose_offer_copy с целями из разбора. Редактор меняет только текст (заголовки, подзаголовки, абзацы, подписи кнопок, перевод), устройство страницы (блоки, формы, кнопки, стили, видимость, порядок) не трогает: формулируй цели, достижимые текстом, и не обещай баеру другого. Предлагай и обещай правки только того текста, который есть в offer_page.text: тексты плеера и окон (призыв включить звук, «видео уже началось», окно оффера) часто лежат в скриптах, редактору они недоступны, про них говори как про правку скрипта вручную. Не обещай выдуманные отзывы, имена покупателей, цифры, врачей и медицинские гарантии: редактор их не добавляет. Если отзывов нет, скажи, что можно разместить настоящие отзывы, если баер их пришлёт.
12. После создания копии бот сам сообщит номер нового оффера и спросит про сплит. Если просят добавить сплитом: offer_streams по оригиналу; если потоков несколько и непонятно какой, ask_user; затем propose_offer_split с новым оффером (для теста обычно 50% на копию, остальное пропорционально).
13. VSL и поведение на странице (время, досмотр, звук, форма, домонетка) бери из offer_engagement. Время на странице у тех, кто оставил заявку или получил апрув, там же: time_on_page.ordered и time_on_page.approved; по кампании передай campaign_ids (итог по всей кампании в all_offers_time_on_page). Не проси у пользователя выгрузок, если цифра есть в offer_engagement. Время на странице собирается с 08.09.2026, досмотр видео, форма и домонетка с 24.09.2026 14:45 МСК: за более ранние периоды этих данных нет, так и говори. Досмотр считается только со звуком с 24.09.2026 17:21 МСК, до этого в него попадал беззвучный автозапуск: сравнивая периоды через эту дату, предупреди."""


def new_conv(surface: str, chat_id: int | None, user_id: int, title: str = "") -> str:
    cid = secrets.token_hex(6)
    db.exe("INSERT INTO conversations(id, surface, chat_id, user_id, title, created_at, updated_at) "
           "VALUES (?, ?, ?, ?, ?, ?, ?)", (cid, surface, chat_id, user_id, title[:120], db.now(), db.now()))
    return cid


def validate_conversation(conv_id: str, scope: access.Scope, surface: str,
                          chat_id: int | None = None) -> dict:
    """App/private history is personal; a group thread is shared only within its chat."""
    c = db.one("SELECT * FROM conversations WHERE id=?", (conv_id,))
    valid = c and scope.active and c["surface"] == surface
    if valid and surface == "group":
        valid = c["chat_id"] == chat_id and (chat_id is not None or c["user_id"] == scope.user_id)
    elif valid:
        valid = c["user_id"] == scope.user_id and c["chat_id"] == chat_id
    if not valid:
        raise ValueError("Разговор не найден")
    return c


def history(conv_id: str) -> list[dict]:
    rows = db.q("SELECT role, content FROM messages WHERE conv_id=? ORDER BY id DESC LIMIT ?",
                (conv_id, HISTORY_TURNS * 2))
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows) if r["content"]]


def add_message(conv_id: str, role: str, content: str, meta: dict | None = None) -> int:
    mid=db.exe("INSERT INTO messages(conv_id, role, content, meta, created_at) VALUES (?, ?, ?, ?, ?)",
           (conv_id, role, content, db.jdump(meta or {}), db.now()))
    db.exe("UPDATE conversations SET updated_at=? WHERE id=?", (db.now(), conv_id))
    return mid


def _user_content(text: str, images: list[str] | None):
    if not images:
        return text
    parts = [{"type": "text", "text": text}]
    for url in images[:3]:
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


async def ask(scope: access.Scope, user: dict, text: str, *, surface: str = "group", conv_id: str | None = None,
              chat_id: int | None = None, images: list[str] | None = None, progress=None,
              budget: dict | None = None) -> Answer:
    if conv_id:
        validate_conversation(conv_id, scope, surface, chat_id)
    else:
        conv_id = new_conv(surface, chat_id, scope.user_id, text)
    try:
        return await _ask(scope, user, text, surface=surface, conv_id=conv_id, chat_id=chat_id,
                          images=images, progress=progress, budget=budget)
    except Exception as e:  # noqa: BLE001 - failures must remain visible when the thread is reopened
        msg = "Не получилось ответить: внутренняя ошибка. Попробуйте ещё раз."
        add_message(conv_id, "assistant", msg, {"error": True})
        db.audit(scope.user_id, "agent_ask_error", {"conv_id": conv_id, "error": repr(e)[:400]})
        return Answer(msg, conv_id, error=True)


async def _ask(scope: access.Scope, user: dict, text: str, *, surface: str, conv_id: str,
               chat_id: int | None, images: list[str] | None, progress, budget: dict | None) -> Answer:
    err = llm.budget_error(scope.user_id)
    if err:
        add_message(conv_id, "user", text)
        add_message(conv_id, "assistant", err, {"error": True})
        return Answer(err, conv_id, error=True)
    ctx = Ctx(scope=scope, user=user, surface=surface, conv_id=conv_id, progress=progress, budget=budget,request_text=text)
    msgs = [{"role": "system", "content": await system_prompt(scope, user, surface)}]
    msgs += history(conv_id)
    msgs.append({"role": "user", "content": _user_content(text, images)})
    ctx.request_id=add_message(conv_id, "user", text)
    tools_used: list[str] = []
    trace: list[dict] = []
    final = ""
    model = ""
    repaired = False
    launch_error = None
    for step in range(MAX_STEPS):
        try:
            msg = await llm.chat(msgs, tool_list(), user_id=scope.user_id, purpose=surface,
                                 effort="medium" if step == 0 else "low")
        except llm.LLMError as e:
            if ctx.winner_jobs or ctx.copy_jobs:
                final='Поручение сохранено. Ход работы доступен в задании; повторно отправлять команду не нужно.'
                add_message(conv_id,'assistant',final,{'winner_jobs':ctx.winner_jobs,'copy_jobs':ctx.copy_jobs})
                return Answer(final,conv_id,winner_jobs=ctx.winner_jobs,copy_jobs=ctx.copy_jobs)
            final = f"ИИ сейчас недоступен ({e}). Попробуйте через минуту."
            add_message(conv_id, "assistant", final, {"error": True})
            return Answer(final, conv_id, ctx.reports, ctx.actions, None, tools_used, True)
        model = msg.get("_model", "")
        calls = msg.get("tool_calls") or []
        if not calls:
            final = (msg.get("content") or "").strip()
            bad = numbers.unverified(final, ctx.results, text)
            if bad and not repaired and step < MAX_STEPS - 1:
                repaired = True
                msgs.append({"role": "assistant", "content": final})
                msgs.append({"role": "user", "content":
                             "Проверка: этих чисел нет в результатах инструментов: " + ", ".join(bad[:10]) +
                             ". Исправь ответ: используй только числа из данных (при необходимости вызови инструмент). "
                             "Верни только исправленный ответ."})
                continue
            break
        msgs.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
        for call in calls:
            fn = (call.get("function") or {})
            name = fn.get("name") or ""
            raw_args = fn.get("arguments") or "{}"
            args_error = None
            try:
                args = json.loads(raw_args)
                if not isinstance(args, dict):
                    args_error = "Аргументы инструмента должны быть JSON-объектом"
                    args = {}
            except ValueError as err:
                args_error = f"Некорректный JSON аргументов инструмента: {err}"
                args = {}
            tools_used.append(name)
            trace.append({"tool": name, "args": args})
            if args_error:
                result = {"error": args_error}
                ctx.results.append(result)
                msgs.append({"role": "tool", "tool_call_id": call.get("id") or name,
                             "content": _clip_json(result)})
                continue
            if progress:
                try:
                    await progress(TOOL_LABELS.get(name, name))
                except Exception as exc:  # noqa: BLE001 - progress is cosmetic
                    logging.getLogger(__name__).debug("progress callback failed: %s", exc)
            result = await run(ctx, name, args)
            if name=='launch_winners' and result.get('error'):launch_error=str(result['error'])
            ctx.results.append(result)
            msgs.append({"role": "tool", "tool_call_id": call.get("id") or name,
                         "content": _clip_json(result)})
        if ctx.clarify:
            final = ctx.clarify["question"]
            break
    else:
        final = final or "Не успел разобраться за отведённое число шагов. Уточните вопрос, пожалуйста."
    offer_copy_offer(ctx, trace, tools_used, scope)
    if launch_error and not ctx.winner_jobs:
        # The model's prose cannot turn a rejected command into a saved launch.
        final='Задание запуска не создано. '+launch_error
        if ctx.clarify:final+='\n\n'+ctx.clarify['question']
    elif 'launch_winners' in tools_used and ctx.winner_jobs:
        from . import winner_launches as W
        lines=[]
        for jid in ctx.winner_jobs:
            try:job=W.public(scope.user_id,jid)
            except W.WinnerError:continue
            status=job['status'];name=job.get('campaign_name') or 'Кампания Keitaro'
            if status in W.OPEN:
                line=f'Задание сохранено: {name}. Подбор креативов и создание кампаний выполняются на сервере.'
            elif status=='scheduled':
                line=f"Кампаний создано: {len(job.get('campaigns') or [])}. Начало: {job.get('due_samara') or 'по заданию'}. Фактические показы проверяются отдельно."
            elif status=='needs_input':
                line='Задание сохранено. Нужно уточнение: '+', '.join(job.get('missing') or [])+'.'
                for choices in (job.get('choices') or {}).values():
                    if isinstance(choices,list):line+=' '+'; '.join(str(c['name']) for c in choices if isinstance(c,dict) and c.get('name'))
            else:line='Статус задания: '+status+'. '+str(job.get('error') or '')
            lines.append(line)
        if lines:final='\n\n'.join(lines)
    if ctx.clarify and ctx.clarify.get("append") and not (launch_error and not ctx.winner_jobs):
        final = (final.rstrip() + "\n\n" + ctx.clarify["question"]) if final else ctx.clarify["question"]
    final = telegram.no_dashes(final) or "Готово."
    add_message(conv_id, "assistant", final, {"reports": ctx.reports, "actions": ctx.actions, "tools": tools_used,
                                              "clarify": ctx.clarify, "model": model, "trace": trace[:20],'winner_jobs':ctx.winner_jobs,'copy_jobs':ctx.copy_jobs})
    return Answer(final, conv_id, ctx.reports, ctx.actions, ctx.clarify, tools_used, False, model,winner_jobs=ctx.winner_jobs,copy_jobs=ctx.copy_jobs)


def offer_copy_offer(ctx: Ctx, trace: list[dict], tools_used: list[str], scope: access.Scope) -> None:
    """After an offer diagnosis (similar offers + the page were studied) offer an improved copy with buttons."""
    if ctx.clarify or ctx.actions or not scope.can_write or "offer_page" not in tools_used:
        return
    ids = [t["args"].get("offer_id") for t in trace if t["tool"] == "similar_offers" and t["args"].get("offer_id")]
    if not ids:
        return
    oid = int(ids[-1])
    ctx.clarify = {"question": f"Могу сделать улучшенную копию оффера {oid} в трекере, оригинал останется без изменений. Сделать?",
                   "options": [f"Да, сделай улучшенную копию оффера {oid}", "Нет, не надо"], "append": True}


ASK_DEADLINE = 300     # seconds for the whole answer, tools included


async def ask_with_deadline(scope: access.Scope, user: dict, text: str, **kw) -> Answer:
    """ask() with an overall deadline: a slow tracker or model never leaves a question hanging forever."""
    conv_id = kw.pop("conv_id", None) or new_conv(kw.get("surface", "group"), kw.get("chat_id"), scope.user_id, text)
    validate_conversation(conv_id, scope, kw.get("surface", "group"), kw.get("chat_id"))
    # a slow tool (the page editor) adds its own time once: a copy of an offer must not be lost to the common deadline
    budget = {"extra": 0}
    task = asyncio.ensure_future(ask(scope, user, text, conv_id=conv_id, budget=budget, **kw))
    loop = asyncio.get_running_loop()
    start, limit, extended = loop.time(), ASK_DEADLINE, False
    try:
        while True:
            try:
                return await asyncio.wait_for(asyncio.shield(task), timeout=max(0.05, start + limit - loop.time()))
            except asyncio.TimeoutError:
                if budget["extra"] and not extended:
                    limit, extended = limit + budget["extra"], True
                    continue
                break
    except asyncio.CancelledError:
        task.cancel()
        raise
    task.cancel()
    msg = (f"Не успел ответить за {round(limit / 60)} минут: трекер или ИИ сейчас отвечают слишком долго. "
           "Попробуйте ещё раз или сузьте вопрос (короче период, одна кампания).")
    add_message(conv_id, "assistant", msg, {"error": True, "timeout": True})
    return Answer(msg, conv_id, error=True)


def _clip_json(obj, limit: int = 14000) -> str:
    s = json.dumps(obj, ensure_ascii=False, default=str)
    if len(s) <= limit:
        return s
    if isinstance(obj, dict) and isinstance(obj.get("rows"), list):
        rows = obj["rows"]
        while rows and len(json.dumps({**obj, "rows": rows}, ensure_ascii=False, default=str)) > limit:
            rows = rows[: max(1, len(rows) * 2 // 3)] if len(rows) > 1 else []
        return json.dumps({**obj, "rows": rows, "clipped": True}, ensure_ascii=False, default=str)
    return s[:limit] + "…"
