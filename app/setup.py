"""One-off Telegram setup: webhook, command list, menu button. Run: python -m app.setup [--dry]"""
import asyncio
import sys

from . import config, telegram

COMMANDS = [
    ("digest", "Сводка за вчера"),
    ("problems", "Что требует внимания"),
    ("top", "Лучшие и худшие связки"),
    ("fb", "Аккаунты и расход FB"),
    ("actions", "Журнал изменений"),
    ("app", "Открыть приложение"),
    ("help", "Что умеет KT Pilot"),
]


async def main(dry: bool) -> None:
    s = config.settings
    if not s.bot_token or not s.public_url or not s.webhook_secret:
        raise ValueError("BOT_TOKEN, PUBLIC_URL and WEBHOOK_SECRET must all be set for setup")
    url = f"{s.public_url}/tg/{s.webhook_secret}"
    commands = [(c, d) for c, d in COMMANDS if c != "fb" or s.fbtool_key]
    group_commands = list(commands)
    if s.bridge_url and s.bridge_secret:   # Facebook through FBTool: launch and autopilot
        commands[-2:-2] = [("launch", "Facebook: запуск рекламы"), ("status", "Facebook: что крутится"),
                           ("proposals", "Facebook: вопросы автопилота"), ("dup", "Facebook: дублирование")]
    elif s.fb_agent_url and s.fb_agent_secret:     # embedded Meta Ads agent: private chats only
        commands[-2:-2] = [("status", "Facebook: адсеты под агентом"), ("proposals", "Facebook: открытые предложения"),
                           ("launch", "Facebook: запуск кампании"), ("dup", "Facebook: дублирование связок")]
    steps = [
        ("setWebhook", {"url": url, "secret_token": s.webhook_secret, "drop_pending_updates": True,
                        "allowed_updates": ["message", "callback_query", "my_chat_member"], "max_connections": 20}),
        ("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in group_commands],
                           "scope": {"type": "all_group_chats"}}),
        ("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in commands]}),
        ("setChatMenuButton", {"menu_button": {"type": "web_app", "text": "KT Pilot",
                                               "web_app": {"url": s.public_url + "/"}}}),
    ]
    if s.bot_profile:
        team = s.team_name
        steps += [
            ("setMyDescription", {"description": f"KT Pilot для команды {team}: отвечает на вопросы о трафике, связках, "
                                                 f"плейсментах и деньгах по данным Keitaro, строит отчёты и по вашей "
                                                 f"кнопке меняет доли офферов в трекере с откатом."}),
            ("setMyShortDescription", {"short_description": f"Помощник баеров {team}: аналитика Keitaro и управление трекером"}),
        ]
    for method, params in steps:
        shown = {k: (v if k != "url" else s.public_url + "/tg/***") for k, v in params.items() if k != "secret_token"}
        if dry:
            print("DRY", method, shown)
            continue
        res = await telegram.api(method, **params)
        print(method, "->", res)
    info = await telegram.api("getWebhookInfo")
    info["url"] = (info.get("url") or "").split("/tg/")[0] + "/tg/***"
    print("webhook:", info)


if __name__ == "__main__":
    asyncio.run(main("--dry" in sys.argv))
