"""Settings from environment. Secrets live only in the server .env file."""
import os
from dataclasses import dataclass, field


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


@dataclass
class Settings:
    # Team
    team_name: str = field(default_factory=lambda: _env("TEAM_NAME", "KT Pilot"))
    bot_profile: bool = field(default_factory=lambda: _env("BOT_PROFILE", "0") == "1")
    # 0 = the bot lives only in private chats (no team group): digests and alerts go to people's DMs
    group_mode: bool = field(default_factory=lambda: _env("GROUP_MODE", "1") == "1")
    # Telegram
    bot_token: str = field(default_factory=lambda: _env("BOT_TOKEN"))
    bot_username: str = field(default_factory=lambda: _env("BOT_USERNAME").lstrip("@"))
    group_chat_id: int = field(default_factory=lambda: _int("GROUP_CHAT_ID", 0))
    webhook_secret: str = field(default_factory=lambda: _env("WEBHOOK_SECRET"))
    # Optional http(s)://user:pass@host:port proxy for calls to api.telegram.org
    telegram_proxy: str = field(default_factory=lambda: _env("TELEGRAM_PROXY"))
    public_url: str = field(default_factory=lambda: _env("PUBLIC_URL").rstrip("/"))
    miniapp_short_name: str = field(default_factory=lambda: _env("MINIAPP_SHORT_NAME"))  # BotFather /newapp, optional
    auto_set_webhook: bool = field(default_factory=lambda: _env("AUTO_SET_WEBHOOK", "0") == "1")
    bot_polling: bool = field(default_factory=lambda: _env("BOT_POLLING", "0") == "1")
    digest_hour: int = field(default_factory=lambda: _int("DIGEST_HOUR", 10))
    # Keitaro
    keitaro_url: str = field(default_factory=lambda: _env("KEITARO_URL").rstrip("/"))
    keitaro_key: str = field(default_factory=lambda: _env("KEITARO_API_KEY"))
    keitaro_report_currency: str = field(default_factory=lambda: _env("KEITARO_REPORT_CURRENCY").strip().upper())
    keitaro_verify_tls: bool = field(default_factory=lambda: _env("KEITARO_VERIFY_TLS", "1") == "1")
    tz: str = field(default_factory=lambda: _env("TZ_NAME", "Europe/Moscow"))
    # LLM (any OpenAI-compatible API: OpenAI, OpenRouter, Gemini, Groq, Ollama, LiteLLM, vLLM, etc.)
    llm_base: str = field(default_factory=lambda: _env("LLM_BASE", "https://api.openai.com/v1").rstrip("/"))
    llm_key: str = field(default_factory=lambda: _env("LLM_KEY"))
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL", "gpt-4o-mini"))
    llm_fallback_model: str = field(default_factory=lambda: _env("LLM_FALLBACK_MODEL"))
    llm_reasoning_effort: str = field(default_factory=lambda: _env("LLM_REASONING_EFFORT").lower())
    llm_timeout: float = field(default_factory=lambda: _float("LLM_TIMEOUT", 90.0))
    # FBTool & optional external autouploader
    fbtool_key: str = field(default_factory=lambda: _env("FBTOOL_KEY"))
    fbtool_base_url: str = field(default_factory=lambda: _env("FBTOOL_BASE_URL", "https://fbtool.pro/api").rstrip("/"))
    bulka_api_key: str = field(default_factory=lambda: _env("BULKA_API_KEY"), repr=False)
    bulka_base_url: str = field(default_factory=lambda: _env("BULKA_BASE_URL").rstrip("/"))
    bulka_ui_url: str = field(default_factory=lambda: _env("BULKA_UI_URL").rstrip("/"))
    bulka_bridge_url: str = field(default_factory=lambda: _env("BULKA_PILOT_BRIDGE_URL").rstrip("/"))
    bulka_bridge_secret: str = field(default_factory=lambda: _env("BULKA_PILOT_BRIDGE_SECRET"), repr=False)
    fbtool_daily_limit: int = field(default_factory=lambda: _int("FBTOOL_DAILY_LIMIT", 100))
    # Embedded Meta Ads agent (autolaunch and auto-rules), its own container on the same bot token
    fb_agent_url: str = field(default_factory=lambda: _env("FB_AGENT_URL").rstrip("/"))
    fb_agent_secret: str = field(default_factory=lambda: _env("FB_AGENT_SECRET"))
    # FBTool bridge: the browser on the server that launches and changes what the FBTool API cannot
    bridge_url: str = field(default_factory=lambda: _env("FBTOOL_BRIDGE_URL").rstrip("/"))
    bridge_secret: str = field(default_factory=lambda: _env("FBTOOL_BRIDGE_SECRET"))
    # Storage and misc
    db_path: str = field(default_factory=lambda: _env("DB_PATH", "/data/pilot.db"))
    owner_ids: str = field(default_factory=lambda: _env("OWNER_TG_IDS"))
    dev_mode: bool = field(default_factory=lambda: _env("DEV_MODE", "0") == "1")
    background: bool = field(default_factory=lambda: _env("BACKGROUND_TASKS", "1") == "1")

    @property
    def owners(self) -> set[int]:
        out = set()
        for part in self.owner_ids.replace(";", ",").split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                out.add(int(part))
        return out


settings = Settings()


def reload() -> Settings:
    global settings
    settings = Settings()
    return settings
