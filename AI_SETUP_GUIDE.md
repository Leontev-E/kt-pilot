[English](AI_SETUP_GUIDE.md) | [Русский](AI_SETUP_GUIDE.ru.md)

# AI Setup & Integration Guide for KT Pilot

This guide is structured both for human engineers and as an autonomous runbook for AI coding agents (Claude Code, Codex CLI, Gemini, Antigravity, Cursor, ChatGPT). It explains how to deploy **KT Pilot** on any server and connect it to **any AI provider**, **any tracker**, and **any autouploader or ad platform**.

---

## 1. Copy-Paste Master Prompt for Any AI Agent

Copy this prompt into your AI coding assistant inside a fresh clone of the repository:

```text
You are deploying and integrating KT Pilot (https://github.com/Leontev-E/kt-pilot) on my server.

Target environment:
- Server SSH/OS: <e.g., Ubuntu 24.04 VPS at your-domain.example>
- Public HTTPS domain: <https://pilot.example.com>
- Telegram Bot Token & Owner ID: <keep secret in .env only, never commit>
- AI / LLM provider: <e.g., OpenAI / OpenRouter / Gemini / DeepSeek / local Ollama>
- Tracker: <Keitaro OR Binom / Voluum / RedTrack / BeMob / Custom API>
- Autouploader / Ad Platform: <Tracker-only OR FBTool / Bulka / Dolphin / Meta Marketing API / TikTok Ads / Custom>

Tasks:
1. Read `README.md`, `AI_SETUP_GUIDE.md`, `.env.example`, `docker-compose.yml`, and `deploy/nginx.conf.example`.
2. Create `.env` from `.env.example` (chmod 600) with real secrets stored ONLY outside git and outside webroots.
3. Configure my chosen LLM in `.env` (`LLM_BASE`, `LLM_KEY`, `LLM_MODEL`, optional `LLM_FALLBACK_MODEL` and `LLM_REASONING_EFFORT`).
4. If my tracker is NOT Keitaro, implement a drop-in adapter behind `app/keitaro.py` matching the Tracker Adapter Contract in `AI_SETUP_GUIDE.md`, keeping all existing `app/analytics.py` and `app/agent.py` consumers working and adding mocked unit tests in `tests/`.
5. If I need another autouploader or ad platform, either configure the built-in providers (`FBTOOL_KEY`, `BULKA_API_KEY` + `BULKA_BASE_URL`, `FB_AGENT_URL`) or implement a new provider module matching the Autouploader Adapter Contract in `AI_SETUP_GUIDE.md` with strict `writes.allowed()` and `httpx.MockTransport` tests.
6. Deploy with `docker compose up -d --build`, configure Nginx/Apache from `deploy/` with TLS and dotfile/backup `403`/`404` blocks, and register Telegram webhook via `python -m app.setup` (or enable `BOT_POLLING=1` / `AUTO_SET_WEBHOOK=1`).
7. Run the full post-deploy verification checklist:
   - `pytest -n auto -q`, `node tests/frontend_regressions.js`, `node tests/winner_frontend.js`
   - `curl https://pilot.example.com/health` -> 200 JSON `{"ok": true, ...}`
   - `curl -I https://pilot.example.com/.env` and `/.git/config` and `/backup.bak` -> 403 or 404
   - Verify `/api/me` rejects unauthenticated requests with 401 and opens cleanly inside Telegram Mini App.
```

---

## 2. Server Deployment Runbook

### Prerequisites

- Linux VPS (Ubuntu 22.04/24.04 or Debian 12) with Docker + Docker Compose v2, OR Python 3.12+
- A domain pointing to your server (`A` record) + TLS certificate (`certbot` / Cloudflare Origin / reverse proxy)
- A Telegram bot token from `@BotFather` and your numeric Telegram user ID (from `@userinfobot` or logs)

### Step-by-step Deploy

1. Clone the repository to `/opt/kt-pilot` (never inside `/var/www/html` or another public webroot):
   ```bash
   sudo mkdir -p /opt/kt-pilot && sudo chown "$USER":"$USER" /opt/kt-pilot
   git clone https://github.com/Leontev-E/kt-pilot.git /opt/kt-pilot
   cd /opt/kt-pilot
   ```
2. Create locked-down configuration and SQLite directory:
   ```bash
   cp .env.example .env
   chmod 600 .env
   mkdir -p data && chmod 700 data
   ```
3. Generate a strong webhook secret and set core variables in `.env`:
   ```bash
   openssl rand -hex 24
   ```
   Fill `BOT_TOKEN`, `OWNER_TG_IDS`, `WEBHOOK_SECRET`, `PUBLIC_URL`, `KEITARO_URL`, `KEITARO_API_KEY`, `LLM_BASE`, `LLM_KEY`, `LLM_MODEL`.
4. Start the container (binds strictly to `127.0.0.1:8078`):
   ```bash
   docker compose up -d --build
   curl -sS http://127.0.0.1:8078/health
   ```
5. Put Nginx or Apache in front using [deploy/nginx.conf.example](deploy/nginx.conf.example) or [deploy/apache.conf.example](deploy/apache.conf.example). Verify TLS works cleanly.
6. Register Telegram webhook and menu button:
   ```bash
   docker compose exec pilot python -m app.setup --dry
   docker compose exec pilot python -m app.setup
   ```
   - **Alternative 1 (Zero CLI setup)**: set `AUTO_SET_WEBHOOK=1` in `.env` and restart the container.
   - **Alternative 2 (No public webhook / behind NAT)**: set `BOT_POLLING=1` and `PUBLIC_URL=""` in `.env`. Bot commands and AI questions work over `getUpdates` without exposing `/tg/*` (note: Telegram Mini App still requires an HTTPS `PUBLIC_URL`).

---

## 3. Connect ANY AI / LLM Provider

KT Pilot talks to any **OpenAI-compatible `/chat/completions` API** via `app/llm.py`. No code edits are needed to switch providers, just update `.env` and restart.

| Provider | `LLM_BASE` | Example `LLM_MODEL` | Notes |
| :--- | :--- | :--- | :--- |
| **OpenAI** | `https://api.openai.com/v1` | `gpt-4o-mini` / `gpt-4.1` / `o3-mini` | `reasoning_effort` auto-enabled for `o1`/`o3`/`o4`/`gpt-5` |
| **OpenRouter** | `https://openrouter.ai/api/v1` | `openai/gpt-4o-mini` / `anthropic/claude-sonnet-4` | Access 100+ models under one key |
| **Anthropic (via LiteLLM or OpenRouter)** | `http://litellm:4000/v1` | `claude-sonnet-4` | Tool-calling works seamlessly |
| **Google Gemini** | `https://generativelanguage.googleapis.com/v1beta/openai` | `gemini-2.5-flash` | Native Google OpenAI-compat endpoint |
| **DeepSeek** | `https://api.deepseek.com/v1` | `deepseek-chat` | Very low cost tool calling |
| **Groq** | `https://api.groq.com/openai/v1` | `llama-3.3-70b-versatile` | Ultra-low latency |
| **Local Ollama (Docker host)** | `http://host.docker.internal:11434/v1` | `qwen2.5:14b-instruct` | `LLM_KEY` can stay empty for local hosts |
| **Local vLLM / LM Studio** | `http://127.0.0.1:8001/v1` | `your-served-model` | Empty `LLM_KEY` allowed automatically for loopback hosts |

### Compatibility Notes in `app/llm.py`

- **Non-reasoning models**: `reasoning_effort` is omitted automatically unless explicitly requested or detected on reasoning model families (`o1`, `o3`, `o4`, `gpt-5`, `deepseek-reasoner`, `qwq`). If an upstream returns HTTP 400 rejecting `reasoning_effort`, `app/llm.py` automatically retries once without it.
- **Fallback chain**: set `LLM_FALLBACK_MODEL` to fail over automatically if your primary model refuses a request or returns an upstream HTTP error.
- **Vision (chart & screenshot analysis)**: ensure your chosen `LLM_MODEL` supports `image_url` multi-part content blocks if buyers send screenshots in Telegram.

---

## 4. Connect ANY Tracker

KT Pilot ships with **Keitaro Admin API v1** in `app/keitaro.py` and reversible tracker mutations in `app/actions.py`.

- Even with **no tracker configured** (`KEITARO_URL=""`), the backend and Mini App boot cleanly (`tracker_ok: false` in `/api/me`), showing a setup prompt on `#home`.
- To integrate **Binom, Voluum, RedTrack, BeMob, AppsFlyer, or a custom SQL/BI backend**, keep the function signatures below inside `app/keitaro.py` (or delegate from `app/keitaro.py` to your new module, e.g. `app/tracker_binom.py`) so `app/analytics.py`, `app/agent.py`, `app/tools.py`, `app/autopilot.py`, and the API router work without touching business logic!

### Tracker Adapter Contract (`app/keitaro.py`)

| Function | Signature / Role | Required Return Shape |
| :--- | :--- | :--- |
| `enabled()` | Check if tracker credentials exist | `bool` |
| `campaigns()` | List all campaigns | `list[{"id": int, "name": str, "alias": str, "state": str, "group_id": int\|None, "domain": str}]` |
| `campaign(cid)` | Fetch full single campaign | `dict` with `id`, `name`, `alias`, `state`, `group_id`, `parameters` |
| `campaign_groups()` | List buyer/team groups | `list[{"id": int, "name": str, "position": int, "type": "campaigns"}]` |
| `group_names()` | Mapping group ID -> label | `dict[int, str]` |
| `offers()` | List offers | `list[{"id": int, "name": str, "group_id": int\|None, "country": list[str], "action_payload": str\|None}]` |
| `streams(campaign_id, fresh=False)` | Streams & weighted offer splits for a campaign | `list[{"id": int, "name": str, "state": str, "offers": [{"offer_id": int, "share": int\|float, "state": str}]}]` |
| `stream(stream_id)` | Single stream payload | `dict` matching item in `streams()` |
| `report(dims, date_from, date_to, filters, measures, sort, limit, ttl, offset, *, strict=False)` | Grouped metrics report | `{"rows": [{dim_keys..., "clicks": int, "conversions": int, "sales": int, "rejected": int, "sale_revenue": float, "lead_revenue": float, "cost": float}], "total": int}` |
| `report_all(dims, date_from, date_to, filters, *, page_size=2000)` | Exhaustive multi-page report | `{"rows": [...], "total": int}` |
| `call(method, path, body=None)` | Raw REST call + write guard (`writes.require_enabled()`) | Parsed JSON `dict`/`list` (`POST /conversions/log`, `/clicks/log`, `PUT /streams/{id}` for offer splits, `POST /offers` for copies) |

### Tracker Mapping Tips

- **Sub IDs / Attribution**: Map your tracker's ad ID sub parameter to `sub_id_6` (or adjust `app/semantics.py` constants for `sub_id_2..sub_id_10`).
- **Write Guard**: Every write method (`PUT`/`POST`/`DELETE` except read-only report/log queries) **must** call `writes.require_enabled()` before hitting the tracker API so the UI kill-switch (`write_enabled=0`) remains enforceable.
- **No silent truncation**: When `strict=True` (used by Autopilot rules), always return accurate `"total"` matching `len(rows)` so `keitaro.complete_rows()` never acts on partial reports.

---

## 5. Connect ANY Autouploader or Ad Platform

### Mode A: Tracker + AI Only (No Autouploaders)

Leave `FBTOOL_KEY`, `BULKA_API_KEY`, `BULKA_BASE_URL`, `FBTOOL_BRIDGE_URL`, and `FB_AGENT_URL` empty in `.env`. KT Pilot runs purely as a Telegram analytics bot, Mini App dashboard, AI analyst, and tracker split/offer manager.

### Mode B: Built-in Providers

- **FBTool**: Set `FBTOOL_KEY` (and optional `FBTOOL_BASE_URL`, `FBTOOL_DAILY_LIMIT`). Optionally attach your browser bridge (`FBTOOL_BRIDGE_URL`, `FBTOOL_BRIDGE_SECRET`) for campaign creation & autopilot pause/resume/copy/delete.
- **External Autouploader API (Bulka protocol)**: Set `BULKA_API_KEY`, `BULKA_BASE_URL` (e.g. `https://your-uploader.example/api`), and optionally `BULKA_UI_URL`, `BULKA_PILOT_BRIDGE_URL`, `BULKA_PILOT_BRIDGE_SECRET`.
- **Standalone FB Agent Container**: Set `FB_AGENT_URL` and `FB_AGENT_SECRET` to embed its `/fb/` routes and Telegram callbacks under KT Pilot's single bot token and RBAC gate.

### Mode C: Connect a Custom Autouploader / Ad Network (Dolphin, Meta Marketing API, TikTok Ads, Google Ads)

Create a client module (e.g. `app/ad_adapter.py`) or plug into the provider abstraction (`app/providers.py`, `app/bridge.py`) following these rules:

1. **Read-Only Discovery**: Expose `accounts()`, `live(account, ad_account)` returning `{"campaigns": {...}, "adsets": {...}, "ads": {...}}`, and `stats(account, dates=...)` returning `{"rows": [{"id": ad_id, "adset_id": ..., "campaign_id": ..., "ad_account_id": ..., "spend": float, "leads": int, "effective_status": str}]}`.
2. **Scoped Cabinet Ownership**: Every ad account launch or status mutation **must** check `cabinets.may_launch(scope, account, ad_account)` (or RBAC `scope_for(user_id)`) and `writes.allowed()`.
3. **Receipts Before Writes**: Persist an intent/receipt row in SQLite (`fb_launches`, `fb_proposals`, or a dedicated receipt table) before sending a non-idempotent POST request to an external ad API. Never auto-retry ambiguous 5xx or timeout responses on ad creation.
4. **Secret Redaction**: Never log or return raw `access_token`, `cookie`, `proxy`, or `Authorization` headers (reuse helpers like `meta_graph._safe()` or `launches._upload_text()`).

---

## 6. Post-Deploy Verification Checklist

Run these checks after every deployment or adapter change:

1. **Health endpoint**: `curl -sS https://pilot.example.com/health` returns `{"ok": true, ...}` with HTTP `200`.
2. **Webhook or Polling**:
   - Webhook mode: `python -m app.setup --dry` or `getWebhookInfo` shows your `PUBLIC_URL/tg/***` with `0` pending errors.
   - Polling mode: container logs show no repeated connection failures.
3. **Secret & Backup Block Check (Reverse Proxy)**:
   - `curl -s -o /dev/null -w "%{http_code}\n" https://pilot.example.com/.env` returns `403` or `404`.
   - `curl -s -o /dev/null -w "%{http_code}\n" https://pilot.example.com/.git/config` returns `403` or `404`.
   - `curl -s -o /dev/null -w "%{http_code}\n" https://pilot.example.com/pilot.db` returns `403` or `404`.
4. **API Auth Gate**: `curl -s -o /dev/null -w "%{http_code}\n" https://pilot.example.com/api/me` returns `401` when `DEV_MODE=0`.
5. **Safe Dry Run**: Open Mini App -> Settings -> verify `write_enabled` switch, run `/digest` in Telegram, and test one read-only AI prompt before enabling autopilot mutations.
