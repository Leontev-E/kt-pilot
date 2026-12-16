[English](AI_SETUP_GUIDE.md) | [Русский](AI_SETUP_GUIDE.ru.md)

# Инструкция для ИИ по развёртыванию и интеграции KT Pilot

Этот документ написан так, чтобы его можно было использовать как пошаговое руководство для инженера или напрямую скопировать в контекст ИИ-ассистента (Claude Code, Codex CLI, Gemini, Antigravity, Cursor, ChatGPT). По нему ИИ сам развернёт **KT Pilot** на любом сервере и подключит **любую ИИ-модель**, **любой трекер** и **любой автозалив**.

---

## 1. Мастер-промпт для ИИ (скопируйте и вставьте)

Откройте свежий клон репозитория и передайте этот промпт вашему ИИ-агенту:

```text
Разверни и настрой KT Pilot (https://github.com/Leontev-E/kt-pilot) под мою инфраструктуру.

Мои параметры:
- Сервер (SSH / ОС): <например, Ubuntu 24.04 VPS>
- Публичный HTTPS-домен: <https://pilot.example.com>
- Бот и ID владельца: токен BOT_TOKEN и OWNER_TG_IDS передам в .env на сервере (никогда не коммить секреты в git)
- Провайдер ИИ / LLM: <OpenAI / OpenRouter / Gemini / DeepSeek / локальная Ollama>
- Трекер: <Keitaro ИЛИ Binom / Voluum / RedTrack / BeMob / свой трекер>
- Автозалив / рекламная платформа: <только трекер БЕЗ автозалива ИЛИ FBTool / Bulka / Dolphin / Meta Marketing API / TikTok Ads / свой сервис>

Задачи:
1. Изучи `README.ru.md`, `AI_SETUP_GUIDE.ru.md`, `.env.example`, `docker-compose.yml` и `deploy/nginx.conf.example`.
2. Создай `.env` из `.env.example` (права `chmod 600 .env`) строго вне вебрутов и вне git.
3. Настрой выбранного LLM-провайдера в `.env` (`LLM_BASE`, `LLM_KEY`, `LLM_MODEL`, при необходимости `LLM_FALLBACK_MODEL` и `LLM_REASONING_EFFORT`).
4. Если мой трекер отличается от Keitaro, реализуй адаптер в `app/keitaro.py` (или вынеси в отдельный модуль с реэкспортом через `app/keitaro.py`) по контракту из раздела 4 `AI_SETUP_GUIDE.ru.md`, не ломая `app/analytics.py` и `app/agent.py`, и добавь юнит-тесты с моками `httpx.MockTransport`.
5. Если нужен другой автозалив или рекламная сеть, настрой встроенные провайдеры (`FBTOOL_KEY`, `BULKA_API_KEY` + `BULKA_BASE_URL`, `FB_AGENT_URL`) или добавь свой модуль по контракту из раздела 5 `AI_SETUP_GUIDE.ru.md`, соблюдая `writes.allowed()` и квитанции идемпотентности.
6. Подними сервис через `docker compose up -d --build`, настрой Nginx/Apache по шаблону из `deploy/` с HTTPS и блокировкой `.env`/`.git`/бэкапов/БД (`403`/`404`), затем зарегистрируй Telegram-вебхук через `python -m app.setup` (или включи `AUTO_SET_WEBHOOK=1` / `BOT_POLLING=1`).
7. Выполни полную проверку после деплоя:
   - `pytest -n auto -q`, `node tests/frontend_regressions.js`, `node tests/winner_frontend.js`
   - `curl https://pilot.example.com/health` возвращает 200 и `{"ok": true, ...}`
   - `https://pilot.example.com/.env`, `/.git/config`, `/backup.bak` отдают 403 или 404
   - `/api/me` без `X-Init-Data` отдаёт 401, а в Telegram Mini App открывается без ошибок.
```

---

## 2. Пошаговое развёртывание на сервере

### Требования

- Linux VPS (Ubuntu 22.04/24.04 или Debian 12) с Docker + Docker Compose v2, либо Python 3.12+
- Доменное имя с A-записью на ваш сервер и TLS-сертификат (Let's Encrypt / Cloudflare)
- Токен бота от `@BotFather` и числовой Telegram ID владельца

### Порядок установки

1. Клонируйте репозиторий в `/opt/kt-pilot` (никогда не кладите код внутрь `/var/www/html` или публичных каталогов):
   ```bash
   sudo mkdir -p /opt/kt-pilot && sudo chown "$USER":"$USER" /opt/kt-pilot
   git clone https://github.com/Leontev-E/kt-pilot.git /opt/kt-pilot
   cd /opt/kt-pilot
   ```
2. Подготовьте конфиг и каталог базы данных:
   ```bash
   cp .env.example .env
   chmod 600 .env
   mkdir -p data && chmod 700 data
   ```
3. Сгенерируйте случайный секрет для Telegram webhook:
   ```bash
   openssl rand -hex 24
   ```
   Заполните в `.env`: `BOT_TOKEN`, `OWNER_TG_IDS`, `WEBHOOK_SECRET`, `PUBLIC_URL`, `KEITARO_URL`, `KEITARO_API_KEY`, `LLM_BASE`, `LLM_KEY`, `LLM_MODEL`.
4. Соберите и запустите контейнер (слушает только `127.0.0.1:8078`):
   ```bash
   docker compose up -d --build
   curl -sS http://127.0.0.1:8078/health
   ```
5. Настройте Nginx или Apache перед портом `8078` по шаблонам [deploy/nginx.conf.example](deploy/nginx.conf.example) или [deploy/apache.conf.example](deploy/apache.conf.example).
6. Зарегистрируйте вебхук и команды в Telegram:
   ```bash
   docker compose exec pilot python -m app.setup --dry
   docker compose exec pilot python -m app.setup
   ```
   - **Альтернатива 1 (авто-настройка)**: добавьте `AUTO_SET_WEBHOOK=1` в `.env`, и приложение само настроит webhook и команды при каждом старте.
   - **Альтернатива 2 (без публичного HTTPS / за NAT)**: задайте `BOT_POLLING=1` и оставьте `PUBLIC_URL=` пустым. Бот будет работать через `getUpdates` (учтите, что для открытия веб-интерфейса Mini App в Telegram по-прежнему нужен публичный HTTPS `PUBLIC_URL`).

---

## 3. Подключение ЛЮБОЙ ИИ-модели (LLM)

Модуль `app/llm.py` работает с любым OpenAI-совместимым API `/chat/completions`. Менять код не требуется, достаточно поправить `.env` и перезапустить сервис.

| Провайдер | `LLM_BASE` | Пример `LLM_MODEL` | Особенности |
| :--- | :--- | :--- | :--- |
| **OpenAI** | `https://api.openai.com/v1` | `gpt-4o-mini` / `gpt-4.1` / `o3-mini` | `reasoning_effort` отправляется только для `o1`/`o3`/`o4`/`gpt-5` |
| **OpenRouter** | `https://openrouter.ai/api/v1` | `openai/gpt-4o-mini` / `anthropic/claude-sonnet-4` | Единый ключ для десятков моделей |
| **Anthropic (через LiteLLM или OpenRouter)** | `http://litellm:4000/v1` | `claude-sonnet-4` | Полная поддержка tool calling |
| **Google Gemini** | `https://generativelanguage.googleapis.com/v1beta/openai` | `gemini-2.5-flash` | Официальный OpenAI-совместимый URL Google |
| **DeepSeek** | `https://api.deepseek.com/v1` | `deepseek-chat` | Дешёвый и быстрый вызов инструментов |
| **Groq** | `https://api.groq.com/openai/v1` | `llama-3.3-70b-versatile` | Сверхбыстрые ответы |
| **Локальная Ollama (на хосте Docker)** | `http://host.docker.internal:11434/v1` | `qwen2.5:14b-instruct` | Для локальных адресов `LLM_KEY` можно не задавать |
| **Локальный vLLM / LM Studio** | `http://127.0.0.1:8001/v1` | `served-model-name` | Локальный loopback пропускает пустой `LLM_KEY` |

### Что уже учтено в `app/llm.py`

- **Защита от 400 на `reasoning_effort`**: параметр передаётся только при явном `LLM_REASONING_EFFORT` или для reasoning-моделей (`o1`, `o3`, `o4`, `gpt-5`, `deepseek-reasoner`, `qwq`). Если провайдер всё равно вернёт HTTP 400 с жалобой на параметр, клиент автоматически повторит запрос без `reasoning_effort`.
- **Резервная модель**: при заполненном `LLM_FALLBACK_MODEL` агент автоматически переключится на запасную модель при отказе или сбое основной.
- **Анализ скриншотов**: если баеры присылают боту картинки, выбирайте мультимодальную модель с поддержкой `image_url`.

---

## 4. Подключение ЛЮБОГО трекера

Штатно поддерживается **Keitaro Admin API v1** (`app/keitaro.py` + `app/actions.py`).

- Даже при полностью пустых `KEITARO_URL` / `KEITARO_API_KEY` бэкенд и Mini App запускаются корректно (`tracker_ok: false` в `/api/me`) и выводят подсказку настройки на главной странице.
- Чтобы подключить **Binom, Voluum, RedTrack, BeMob, AppsFlyer или собственную БД**, сохраните контракт функций ниже в `app/keitaro.py` (либо подключите свой модуль внутри `app/keitaro.py`). Тогда вся аналитика (`app/analytics.py`), ИИ-агент (`app/agent.py`, `app/tools.py`) и автопилот (`app/autopilot.py`) заработают без переписывания ядра!

### Контракт адаптера трекера (`app/keitaro.py`)

| Функция | Назначение | Ожидаемый формат возврата |
| :--- | :--- | :--- |
| `enabled()` | Проверка наличия URL и ключа | `bool` |
| `campaigns()` | Список кампаний | `list[{"id": int, "name": str, "alias": str, "state": str, "group_id": int\|None, "domain": str}]` |
| `campaign(cid)` | Карточка одной кампании | `dict` с полями `id`, `name`, `alias`, `state`, `group_id`, `parameters` |
| `campaign_groups()` | Группы (баеры/команды) | `list[{"id": int, "name": str, "position": int, "type": "campaigns"}]` |
| `group_names()` | Словарь ID группы -> название | `dict[int, str]` |
| `offers()` | Список офферов | `list[{"id": int, "name": str, "group_id": int\|None, "country": list[str], "action_payload": str\|None}]` |
| `streams(campaign_id, fresh=False)` | Потоки и сплит офферов | `list[{"id": int, "name": str, "state": str, "offers": [{"offer_id": int, "share": int\|float, "state": str}]}]` |
| `stream(stream_id)` | Данные одного потока | `dict` формата элемента `streams()` |
| `report(dims, date_from, date_to, filters, measures, sort, limit, ttl, offset, *, strict=False)` | Групповой отчёт | `{"rows": [{dim_keys..., "clicks": int, "conversions": int, "sales": int, "rejected": int, "sale_revenue": float, "lead_revenue": float, "cost": float}], "total": int}` |
| `report_all(dims, date_from, date_to, filters, *, page_size=2000)` | Полный отчёт по страницам | `{"rows": [...], "total": int}` |
| `call(method, path, body=None)` | Низкоуровневый REST-вызов с проверкой `writes.require_enabled()` | Распарсенный JSON (`POST /conversions/log`, `/clicks/log`, `PUT /streams/{id}` для сплита, `POST /offers` для копии) |

### Важные правила при адаптации трекера

- **Разметка меток**: параметр ID объявления маппится на `sub_id_6` (наименования полей описаны в `app/semantics.py`).
- **Переключатель записи**: любые мутации (`PUT`/`POST`/`DELETE`, кроме чтения отчётов и логов) обязаны вызывать `writes.require_enabled()`.
- **Никакой скрытой обрезки при `strict=True`**: автопилот сверяет `total == len(rows)` через `keitaro.complete_rows()` и не принимает автоматические решения на неполных ответах.

---

## 5. Подключение ЛЮБОГО автозалива и рекламной сети

### Режим А: только трекер + ИИ (без автозаливов)

Оставьте `FBTOOL_KEY`, `BULKA_API_KEY`, `BULKA_BASE_URL`, `FBTOOL_BRIDGE_URL` и `FB_AGENT_URL` пустыми. KT Pilot будет работать как Telegram-аналитик, веб-дашборд и инструмент управления сплитами/офферами в трекере.

### Режим Б: встроенные интеграции

- **FBTool**: задайте `FBTOOL_KEY` (при необходимости `FBTOOL_BASE_URL` и `FBTOOL_DAILY_LIMIT`). Для автопилота и запусков через браузерный мост также задайте `FBTOOL_BRIDGE_URL` и `FBTOOL_BRIDGE_SECRET`.
- **Внешний автозалив (протокол Bulka)**: задайте `BULKA_API_KEY`, `BULKA_BASE_URL` (например `https://your-uploader.example/api`), а при наличии интерфейса также `BULKA_UI_URL`, `BULKA_PILOT_BRIDGE_URL`, `BULKA_PILOT_BRIDGE_SECRET`.
- **Выделенный FB-агент**: задайте `FB_AGENT_URL` и `FB_AGENT_SECRET` для проксирования `/fb/` и апдейтов внутри одного бота и единой системы ролей.

### Режим В: подключение собственного автозалива (Dolphin, прямой Meta Marketing API, TikTok Ads, Google Ads)

Создайте модуль (например, `app/ad_adapter.py`) или адаптируйте `app/providers.py` / `app/bridge.py`, соблюдая 4 обязательных инварианта безопасности:

1. **Чтение иерархии и расхода**: реализуйте `accounts()`, `live(account, ad_account)` (`{"campaigns": {...}, "adsets": {...}, "ads": {...}}`) и `stats(account, dates=...)` (`{"rows": [{"id": ad_id, "adset_id": ..., "campaign_id": ..., "ad_account_id": ..., "spend": float, "leads": int, "effective_status": str}]}`).
2. **Проверка прав на кабинет**: перед любым запуском или сменой статуса проверяйте `cabinets.may_launch(scope, account, ad_account)` и `writes.allowed()`.
3. **Квитанции до отправки записи**: фиксируйте намерение записи в SQLite до внешнего неидемпотентного `POST`-запроса; при таймауте или `5xx` никогда не делайте автоматический повтор создания кампании без сверки факта.
4. **Редакция секретов**: токены доступа, куки и пароли прокси никогда не должны попадать в ответы API и логи (используйте фильтрацию как в `meta_graph._safe()` и `launches._upload_text()`).

---

## 6. Чек-лист проверки после развёртывания

1. **Проверка `/health`**: `curl -sS https://pilot.example.com/health` возвращает HTTP `200` и `{"ok": true, ...}`.
2. **Telegram**:
   - Для webhook: `python -m app.setup --dry` и `getWebhookInfo` показывают ваш `PUBLIC_URL/tg/***` без `last_error_message`.
   - Для polling: в логах контейнера нет повторяющихся ошибок сети.
3. **Закрытые конфиги и бэкапы**:
   - `https://pilot.example.com/.env`, `/.git/config`, `/pilot.db`, `/backup.bak` возвращают `403` или `404`.
4. **Авторизация API**: запрос к `/api/me` без заголовка `X-Init-Data` возвращает `401` (`DEV_MODE=0`).
5. **Безопасный старт**: откройте Mini App -> Настройки, убедитесь в состоянии `write_enabled`, проверьте `/digest` и один вопрос к ИИ перед включением автопилота.
