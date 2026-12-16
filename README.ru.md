[English](README.md) | [Русский](README.ru.md)

# KT Pilot

[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![CI](https://github.com/Leontev-E/kt-pilot/actions/workflows/ci.yml/badge.svg)](https://github.com/Leontev-E/kt-pilot/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**KT Pilot** - открытый Telegram-бот и Telegram Mini App ассистент для арбитражных команд и медиабаеров. Объединяет трекер, рекламные кабинеты, автозаливы и ИИ-аналитика на базе любой OpenAI-совместимой модели на вашем сервере с ролевым доступом (RBAC), обратимыми изменениями и надёжными квитанциями операций.

> **Разворачиваете с помощью ИИ-ассистента?** Отправьте файл [AI_SETUP_GUIDE.ru.md](AI_SETUP_GUIDE.ru.md) ([English](AI_SETUP_GUIDE.md)) в Claude, ChatGPT, Gemini, Codex или Cursor. Внутри готовый мастер-промпт и контракты адаптеров для подключения к **любому серверу**, **любой ИИ-модели**, **любому трекеру** и **любому автозаливу**.

> **Обзор результатов тестирования:** подробный разбор и итоги тестов в работе смотрите в [посте в Telegram-канале](https://t.me/boostclicks/729).

---

## Скриншоты

| Мобильная светлая (`#home`) | Мобильная тёмная (`#home`) | Связки (`#bundles`) | ИИ-аналитик (`#ai`) |
| :---: | :---: | :---: | :---: |
| ![Dashboard Light](docs/screenshots/dashboard-light.png) | ![Dashboard Dark](docs/screenshots/dashboard-dark.png) | ![Bundles Dark](docs/screenshots/bundles-dark.png) | ![AI Analyst](docs/screenshots/ai-analyst.png) |

<details>
<summary>Десктопный обзор (1280x800, адаптивная тёмная тема)</summary>

![Desktop Overview](docs/screenshots/desktop-overview.png)

</details>

---

## Основные возможности

- **Telegram-бот и командный чат (`app/bot.py`)**: утренние сводки, алерты по аномалиям (падение CR, остановка лидов, отказы), команды `/digest`, `/problems`, `/top`, `/actions`, `/fb`, интерактивные кнопки и разбор скриншотов. Работает как в супергруппе команды, так и только в личных сообщениях (`GROUP_MODE=0`).
- **Telegram Mini App (`web/`)**: быстрое приложение на чистом JS без сборки, с адаптивной **светлой и тёмной темой**, синхронизированной с `Telegram.WebApp.colorScheme` и системной темой ОС, а также ручным переключателем в шапке.
- **ИИ-аналитик с проверкой цифр (`app/agent.py`, `app/tools.py`, `app/numbers.py`)**: вызывает инструменты отчётов трекера, анализирует вовлечённость лендингов/VSL (`app/mechanics.py`) и автоматически перепроверяет числа в ответе, исключая выдуманную статистику.
- **Безопасные изменения в трекере (`app/actions.py`)**: предпросмотр сплитов по офферам, создание копий офферов, одобрение рискованных правок тимлидом/овнером и откат в один клик.
- **Автопилот и библиотека правил (`app/autopilot.py`, `app/rules.py`, `app/rule_presets.py`, `app/profit_hold.py`)**: версионируемые пресеты правил (стоп без лидов, дорогой CPL, ожидание положительного ROI, серия убыточных копий, ночной рестарт, безопасное копирование) в рамках лимитов владельца.
- **Модульные интеграции**:
  - **ИИ / LLM (`app/llm.py`)**: любой OpenAI-совместимый API `/chat/completions` (OpenAI, OpenRouter, Gemini, DeepSeek, Groq, локальная Ollama/vLLM), резервная модель и авто-определение `reasoning_effort`.
  - **Трекеры (`app/keitaro.py`)**: встроенный клиент Keitaro Admin API v1 и чёткий контракт адаптера для подключения других трекеров. Приложение корректно запускается и работает даже без настроенных ключей трекера.
  - **Автозаливы и рекламные платформы (`app/fbtool.py`, `app/bridge.py`, `app/bulka.py`, `app/fbagent.py`, `app/meta_graph.py`)**: опциональные интеграции с FBTool, Bulka, браузерным мостом и встроенным FB-агентом, либо работа только в режиме аналитики трекера.

---

## Архитектура

```mermaid
flowchart LR
    TG["Telegram-бот и Mini App"] -->|"Webhook / Polling + HMAC InitData"| API["FastAPI-бэкенд (app/main.py)"]
    API --> AUTH["RBAC и аудит (app/access.py, app/db.py)"]
    API --> AI["ИИ-агент и инструменты (app/agent.py, app/llm.py)"]
    API --> AP["Автопилот и правила (app/autopilot.py, app/policy.py)"]
    API --> TRK["Клиент трекера (app/keitaro.py)"]
    API --> ADS["Рекламные провайдеры (fbtool / bulka / bridge / meta_graph)"]
    AUTH --> DB[("SQLite WAL (/data/pilot.db)")]
    AI -->|"OpenAI-совместимый API"| LLM["OpenAI / OpenRouter / Gemini / Ollama"]
    TRK -->|"Admin API v1"| KT["Keitaro или свой трекер"]
    ADS --> META["FBTool / Bulka / Свой автозалив"]
```

---

## Быстрый старт

### Вариант 1: Docker Compose (рекомендуется)

```bash
git clone https://github.com/Leontev-E/kt-pilot.git
cd kt-pilot
cp .env.example .env
# Заполните .env: BOT_TOKEN, OWNER_TG_IDS, WEBHOOK_SECRET, PUBLIC_URL, KEITARO_URL, KEITARO_API_KEY, LLM_BASE, LLM_KEY
mkdir -p data
docker compose up -d --build
```

Регистрация вебхука и команд бота:

```bash
docker compose exec pilot python -m app.setup --dry
docker compose exec pilot python -m app.setup
```

Либо включите `AUTO_SET_WEBHOOK=1` в `.env` для автоматической настройки при старте, либо используйте long polling (`BOT_POLLING=1`) без внешнего HTTPS-вебхука.

### Вариант 2: Локальный Python 3.12

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
# Для локального запуска задайте DB_PATH=./data/pilot.db и BOT_POLLING=1
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Проверка состояния:

```bash
curl -sS http://127.0.0.1:8000/health
```

---

## Основные переменные `.env`

| Переменная | Обязательна | По умолчанию | Назначение |
| :--- | :--- | :--- | :--- |
| `TEAM_NAME` | Нет | `KT Pilot` | Название команды в боте и Mini App |
| `OWNER_TG_IDS` | Да | `""` | Telegram user ID владельцев через запятую |
| `BOT_TOKEN` | Да | `""` | Токен бота от `@BotFather` |
| `BOT_USERNAME` | Нет | `""` | Логин бота без `@` (определяется автоматически через `getMe`) |
| `PUBLIC_URL` | Для Mini App / Webhook | `""` | Публичный HTTPS-адрес сервера (без слэша на конце) |
| `WEBHOOK_SECRET` | Для Webhook | `""` | Секретный путь и заголовок `X-Telegram-Bot-Api-Secret-Token` |
| `AUTO_SET_WEBHOOK` | Нет | `0` | `1` включает авто-регистрацию вебхука и команд при запуске |
| `BOT_POLLING` | Нет | `0` | `1` запускает long polling (`getUpdates`) вместо webhook |
| `GROUP_MODE` | Нет | `1` | `1` - работа в группе и личке; `0` - только личные сообщения |
| `TELEGRAM_PROXY` | Нет | `""` | Прокси (`http://` или `socks5://`) для `api.telegram.org` |
| `KEITARO_URL` | Желательно | `""` | URL вашего Keitaro или кастомного трекера |
| `KEITARO_API_KEY` | Желательно | `""` | Ключ Admin API трекера |
| `KEITARO_VERIFY_TLS` | Нет | `1` | `0` только для самоподписанных TLS-сертификатов |
| `TZ_NAME` | Нет | `Europe/Moscow` | Часовой пояс отчётов и сводок |
| `DIGEST_HOUR` | Нет | `10` | Час утренней сводки (`0`-`23`) |
| `LLM_BASE` | Для ИИ | `https://api.openai.com/v1` | Базовый URL OpenAI-совместимого API |
| `LLM_KEY` | Для облачных LLM | `""` | Ключ API ИИ (для локальной Ollama можно оставить пустым) |
| `LLM_MODEL` | Нет | `gpt-4o-mini` | Основная модель |
| `LLM_FALLBACK_MODEL` | Нет | `""` | Резервная модель при ошибке или отказе основной |
| `LLM_REASONING_EFFORT` | Нет | `""` | Принудительно `low`/`medium`/`high` (иначе авто для reasoning-моделей) |
| `FBTOOL_KEY` | Опционально | `""` | Ключ FBTool API |
| `FBTOOL_BASE_URL` | Нет | `https://fbtool.pro/api` | Настраиваемый endpoint FBTool |
| `BULKA_API_KEY` | Опционально | `""` | Ключ внешнего автозалива Bulka |
| `BULKA_BASE_URL` | Опционально | `""` | URL API внешнего автозалива |
| `DB_PATH` | Нет | `/data/pilot.db` | Путь к базе SQLite (режим WAL) |
| `BACKGROUND_TASKS` | Нет | `1` | `1` включает планировщик и автопилот |
| `DEV_MODE` | В проде `0` | `0` | Локальный отладочный режим (`?dev=<tg_id>`). В продакшене только `0`! |

---

## Безопасность и прокси

1. Проксируйте порт `8078` (`127.0.0.1` в `docker-compose.yml`) через Nginx или Apache с HTTPS.
2. Готовые шаблоны конфигураций лежат в [deploy/nginx.conf.example](deploy/nginx.conf.example) и [deploy/apache.conf.example](deploy/apache.conf.example). Они блокируют скрытые файлы (`/.env`, `/.git`), бэкапы (`.bak`, `.old`, `.save`) и базы данных (`.db`, `.sqlite`, `.sql`) кодом `403`/`404`.
3. В продакшене держите `DEV_MODE=0`, чтобы все запросы `/api/*` проверяли подпись Telegram `X-Init-Data`.
4. Подробнее о встроенных механизмах защиты смотрите в [SECURITY.md](SECURITY.md).

---

## Тестирование

Все внешние API замоканы через `httpx.MockTransport` и изолированную SQLite-базу:

```bash
pip install -r requirements.txt pytest pytest-xdist
pytest -n auto -q
node tests/frontend_regressions.js
node tests/winner_frontend.js
```

Локальный предпросмотр интерфейса с демо-данными:

```bash
python tests/dev_server.py
# Откройте http://127.0.0.1:8765/?dev=100000001
```

---

## Навигация по документации

- **English**: [README.md](README.md) | [AI_SETUP_GUIDE.md](AI_SETUP_GUIDE.md)
- **Русский**: [README.ru.md](README.ru.md) | [AI_SETUP_GUIDE.ru.md](AI_SETUP_GUIDE.ru.md)
- **Прочее**: [CONTRIBUTING.md](CONTRIBUTING.md) | [SECURITY.md](SECURITY.md) | [LICENSE](LICENSE)

---

## Автор и ссылки

- **Telegram-канал**: [t.me/boostclicks](https://t.me/boostclicks)
- **Сайт**: [boostclicks.tech](https://boostclicks.tech/)
- **Обзор результатов тестирования**: [t.me/boostclicks/729](https://t.me/boostclicks/729)
