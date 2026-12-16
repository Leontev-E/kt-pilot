[English](README.md) | [Русский](README.ru.md)

# KT Pilot

[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![CI](https://github.com/Leontev-E/kt-pilot/actions/workflows/ci.yml/badge.svg)](https://github.com/Leontev-E/kt-pilot/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**KT Pilot** is an open-source Telegram Bot and Telegram Mini App assistant for performance marketing teams and media buyers. It connects your tracker, ad accounts, autouploaders, and an OpenAI-compatible AI analyst in one self-hosted control plane with strict RBAC, reversible actions, and durable idempotency receipts.

> **Deploying with an AI coding assistant?** Hand [AI_SETUP_GUIDE.md](AI_SETUP_GUIDE.md) ([Russian](AI_SETUP_GUIDE.ru.md)) to Claude, ChatGPT, Gemini, Codex, or Cursor. It includes a copy-paste Master Prompt and adapter contracts to connect **any server**, **any AI/LLM**, **any tracker**, and **any autouploader**.

> **Test results & review:** Read the breakdown of live testing results in this [Telegram post](https://t.me/boostclicks/729) (Russian).

---

## Screenshots

| Mobile Light (`#home`) | Mobile Dark (`#home`) | Bundles (`#bundles`) | AI Analyst (`#ai`) |
| :---: | :---: | :---: | :---: |
| ![Dashboard Light](docs/screenshots/dashboard-light.png) | ![Dashboard Dark](docs/screenshots/dashboard-dark.png) | ![Bundles Dark](docs/screenshots/bundles-dark.png) | ![AI Analyst](docs/screenshots/ai-analyst.png) |

<details>
<summary>Desktop Overview (1280x800, Adaptive Dark Mode)</summary>

![Desktop Overview](docs/screenshots/desktop-overview.png)

</details>

---

## Core Capabilities

- **Telegram Bot & Group Assistant (`app/bot.py`)**: Morning digests, anomaly alerts (CR drops, zero leads, rejected conversions), `/digest`, `/problems`, `/top`, `/actions`, `/fb`, interactive inline buttons, and photo/screenshot analysis. Works in a bound team supergroup or private DMs (`GROUP_MODE=0`).
- **Telegram Mini App (`web/`)**: Fast vanilla JS SPA with adaptive **Light & Dark Theme** automatically synced to Telegram WebApp `colorScheme` and OS `prefers-color-scheme`, plus manual toggle. Zero build step required.
- **Grounded AI Analyst (`app/agent.py`, `app/tools.py`, `app/numbers.py`)**: Tool-calling assistant that queries live tracker reports, landing/VSL engagement (`app/mechanics.py`), and ad spend, then runs automated numeric verification (`numbers.unverified`) to prevent hallucinated metrics.
- **Reversible Tracker Actions (`app/actions.py`)**: Buyers and leads can preview and apply offer-split weight changes and offer copy creation with one-click rollback and approval workflows for high-risk edits.
- **Autopilot & Rule Presets (`app/autopilot.py`, `app/rules.py`, `app/rule_presets.py`, `app/profit_hold.py`)**: Version-pinned campaign rules (zero-lead stop, high-CPL pause, ROI profit hold, unprofitable streak stop, scheduled midnight restarts, safe adset duplication) bounded by per-buyer owner limits.
- **Modular Integrations**:
  - **AI / LLM (`app/llm.py`)**: Any OpenAI-compatible `/chat/completions` provider (OpenAI, OpenRouter, Gemini, DeepSeek, Groq, local Ollama/vLLM) with optional fallback model and automatic `reasoning_effort` compatibility.
  - **Trackers (`app/keitaro.py`)**: Built-in Keitaro Admin API v1 client, cleanly replaceable via the adapter contract in [AI_SETUP_GUIDE.md](AI_SETUP_GUIDE.md). Runs gracefully even when tracker keys are not configured yet.
  - **Ad Platforms / Autouploaders (`app/fbtool.py`, `app/bridge.py`, `app/bulka.py`, `app/fbagent.py`, `app/meta_graph.py`)**: Optional integrations for FBTool, Bulka, browser bridge, and embedded FB Agent, plus tracker-only mode out of the box.

---

## Architecture

```mermaid
flowchart LR
    TG["Telegram Bot & Mini App"] -->|"Webhook / Polling + HMAC InitData"| API["FastAPI Backend (app/main.py)"]
    API --> AUTH["RBAC & Audit (app/access.py, app/db.py)"]
    API --> AI["AI Agent & Tools (app/agent.py, app/llm.py)"]
    API --> AP["Autopilot & Rules (app/autopilot.py, app/policy.py)"]
    API --> TRK["Tracker Client (app/keitaro.py)"]
    API --> ADS["Ad Providers (fbtool / bulka / bridge / meta_graph)"]
    AUTH --> DB[("SQLite WAL (/data/pilot.db)")]
    AI -->|"OpenAI-Compatible API"| LLM["OpenAI / OpenRouter / Gemini / Ollama"]
    TRK -->|"Admin API v1"| KT["Keitaro or Custom Tracker"]
    ADS --> META["FBTool / Bulka / Custom Uploader"]
```

---

## Quick Start

### Option 1: Docker Compose (Recommended)

```bash
git clone https://github.com/Leontev-E/kt-pilot.git
cd kt-pilot
cp .env.example .env
# Edit .env: set BOT_TOKEN, OWNER_TG_IDS, WEBHOOK_SECRET, PUBLIC_URL, KEITARO_URL, KEITARO_API_KEY, LLM_BASE, LLM_KEY
mkdir -p data
docker compose up -d --build
```

Register Telegram webhook and bot commands:

```bash
docker compose exec pilot python -m app.setup --dry
docker compose exec pilot python -m app.setup
```

Or enable automatic setup on boot by setting `AUTO_SET_WEBHOOK=1` in `.env`, or run without HTTPS via long polling (`BOT_POLLING=1`).

### Option 2: Local Python 3.12

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
# Set DB_PATH=./data/pilot.db and BOT_POLLING=1 for local dev without webhook
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Verify health:

```bash
curl -sS http://127.0.0.1:8000/health
```

---

## Configuration (`.env`)

| Variable | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| `TEAM_NAME` | No | `KT Pilot` | Team label shown in bot messages and UI |
| `OWNER_TG_IDS` | Yes | `""` | Comma-separated permanent Telegram Owner IDs |
| `BOT_TOKEN` | Yes | `""` | Telegram Bot token from `@BotFather` |
| `BOT_USERNAME` | No | `""` | Bot username without `@` (auto-discovered via `getMe` if empty) |
| `PUBLIC_URL` | For Mini App / Webhook | `""` | Public HTTPS URL of your deployment (no trailing slash) |
| `WEBHOOK_SECRET` | For Webhook | `""` | Secret path & `X-Telegram-Bot-Api-Secret-Token` header value |
| `AUTO_SET_WEBHOOK` | No | `0` | Set `1` to auto-call `setWebhook` & `setMyCommands` on startup |
| `BOT_POLLING` | No | `0` | Set `1` to run long polling (`getUpdates`) instead of webhook |
| `GROUP_MODE` | No | `1` | `1` enables team group chats; `0` restricts bot to private DMs |
| `TELEGRAM_PROXY` | No | `""` | Optional proxy (`http://` or `socks5://`) for `api.telegram.org` |
| `KEITARO_URL` | Recommended | `""` | Base URL of your Keitaro (or adapter) tracker |
| `KEITARO_API_KEY` | Recommended | `""` | Tracker Admin API key |
| `KEITARO_VERIFY_TLS` | No | `1` | Set `0` only if tracker uses a self-signed certificate |
| `TZ_NAME` | No | `Europe/Moscow` | Default timezone for reports and digests |
| `DIGEST_HOUR` | No | `10` | Default morning digest hour (`0` to `23`) |
| `LLM_BASE` | For AI | `https://api.openai.com/v1` | OpenAI-compatible base URL |
| `LLM_KEY` | Cloud LLM | `""` | LLM API key (can stay empty for local Ollama/vLLM) |
| `LLM_MODEL` | No | `gpt-4o-mini` | Primary model identifier |
| `LLM_FALLBACK_MODEL` | No | `""` | Optional secondary model on refusal or upstream error |
| `LLM_REASONING_EFFORT` | No | `""` | Override `low`/`medium`/`high` (auto-detected for reasoning models) |
| `FBTOOL_KEY` | Optional | `""` | FBTool API key (optional) |
| `FBTOOL_BASE_URL` | No | `https://fbtool.pro/api` | Configurable FBTool endpoint |
| `BULKA_API_KEY` | Optional | `""` | Optional external Bulka autouploader API key |
| `BULKA_BASE_URL` | Optional | `""` | Optional Bulka API endpoint |
| `DB_PATH` | No | `/data/pilot.db` | SQLite database file path (WAL mode) |
| `BACKGROUND_TASKS` | No | `1` | `1` enables scheduler & autopilot loops |
| `DEV_MODE` | Keep `0` in prod | `0` | Local browser preview bypass (`?dev=<tg_id>`). Never enable in production! |

---

## Security & Reverse Proxy

1. Always terminate TLS with Nginx or Apache in front of port `8078` (`127.0.0.1` loopback binding in `docker-compose.yml`).
2. Ready-to-use hardened configs are provided in [deploy/nginx.conf.example](deploy/nginx.conf.example) and [deploy/apache.conf.example](deploy/apache.conf.example). Both explicitly return `403`/`404` on dotfiles (`/.env`, `/.git`), backup suffixes (`.bak`, `.old`, `.save`), and database extensions (`.db`, `.sqlite`, `.sql`).
3. Keep `DEV_MODE=0` in production so `/api/*` enforces Telegram WebApp HMAC signatures (`X-Init-Data`).
4. Review [SECURITY.md](SECURITY.md) before public deployment.

---

## Testing

Run the full test suite (all external services are mocked in memory via `httpx.MockTransport` and an isolated SQLite DB):

```bash
pip install -r requirements.txt pytest pytest-xdist
pytest -n auto -q
node tests/frontend_regressions.js
node tests/winner_frontend.js
```

For local UI preview with synthetic demo data:

```bash
python tests/dev_server.py
# Open http://127.0.0.1:8765/?dev=100000001
```

---

## Documentation Index

- **English**: [README.md](README.md) | [AI_SETUP_GUIDE.md](AI_SETUP_GUIDE.md)
- **Russian**: [README.ru.md](README.ru.md) | [AI_SETUP_GUIDE.ru.md](AI_SETUP_GUIDE.ru.md)
- **Governance**: [CONTRIBUTING.md](CONTRIBUTING.md) | [SECURITY.md](SECURITY.md) | [LICENSE](LICENSE)

---

## Author & Links

- **Telegram Channel**: [t.me/boostclicks](https://t.me/boostclicks)
- **Website**: [boostclicks.tech](https://boostclicks.tech/)
- **Testing Results Review**: [t.me/boostclicks/729](https://t.me/boostclicks/729)
