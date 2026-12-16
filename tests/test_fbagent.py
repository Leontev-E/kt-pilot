"""Embedded Meta Ads agent (TEAM_B): Mini App proxy under /fb/ and forwarding of the agent's Telegram updates."""
import json
from urllib.parse import unquote

import httpx
from fastapi.testclient import TestClient

from app import access, bot, config, fbagent
from tests.conftest import BUYER, OWNER, run

AGENT_HTML = """<!doctype html><html><head><title>Meta Ads Agent</title><style>:root{--bg:red}</style></head>
<body><div class="top"><h1 id="title">Meta Ads Agent</h1></div><script>const BASE = window.API_BASE || '';</script></body></html>"""


class FakeAgent:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.down = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("down")
        p = request.url.path
        if p == "/":
            return httpx.Response(200, text=AGENT_HTML, headers={"content-type": "text/html"})
        if p == "/internal/tg-update":
            return httpx.Response(200 if request.headers.get("x-internal-secret") == "agent-secret" else 403, json={"ok": True})
        if p == "/api/me":
            return httpx.Response(200, json={"role": request.headers.get("x-host-role"),
                                             "name": unquote(request.headers.get("x-host-name", ""))})
        if p.startswith("/api/creatives/") and p.endswith("/preview"):
            return httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png", "x-secret-internal": "no"})
        if p == "/api/launch":
            return httpx.Response(200, json={"echo": json.loads(request.content), "q": request.url.query.decode()})
        return httpx.Response(404, json={"detail": "nope"})


def setup(enabled=True):
    access.touch_user(OWNER)
    access.touch_user(BUYER)
    access.set_role(BUYER["id"], "buyer", [4], OWNER["id"])
    config.settings.fb_agent_url = "http://meta-agent-klm:8080" if enabled else ""
    config.settings.fb_agent_secret = "agent-secret" if enabled else ""
    config.settings.group_mode = False
    agent = FakeAgent()
    fbagent.transport = httpx.MockTransport(agent.handler)
    fbagent._client = None
    return agent


def dm(text, frm=BUYER, reply_to=None):
    m = {"message_id": 7, "date": 1, "chat": {"id": frm["id"], "type": "private"}, "from": frm, "text": text}
    if reply_to:
        m["reply_to_message"] = reply_to
    return {"update_id": 1, "message": m}


def forwarded(agent):
    return [json.loads(r.content) for r in agent.requests if r.url.path == "/internal/tg-update"]


def test_agent_commands_and_buttons_are_forwarded(env):
    agent = setup()
    run(bot.handle_update(dm("/status")))
    run(bot.handle_update(dm("да", reply_to={"message_id": 3, "text": "Предложение #12 · высокий CPL", "from": {"id": 1}})))
    run(bot.handle_update({"update_id": 2, "callback_query": {"id": "q1", "from": BUYER, "data": "prop:12:yes", "chat_instance": "1",
                                                              "message": {"message_id": 3, "chat": {"id": BUYER["id"]}}}}))
    fw = forwarded(agent)
    assert [x["update"].get("message", {}).get("text") for x in fw[:2]] == ["/status", "да"]
    assert fw[2]["update"]["callback_query"]["data"] == "prop:12:yes"
    assert all(x["user"]["id"] == BUYER["id"] and x["user"]["role"] == "buyer" and "Тимур" in x["user"]["name"]
               and x["user"]["username"] == "timur" for x in fw)
    # KT Pilot keeps its own commands and free questions; access management never reaches the agent
    for text in ("/problems", "/help", "/team", "/invite"):
        run(bot.handle_update(dm(text)))
    assert len(forwarded(agent)) == 3


def test_no_access_no_forwarding(env):
    agent = setup()
    stranger = {"id": 777, "first_name": "Кто-то"}
    run(bot.handle_update(dm("/status", frm=stranger)))
    run(bot.handle_update({"update_id": 2, "callback_query": {"id": "q2", "from": stranger, "data": "prop:1:yes", "chat_instance": "1",
                                                              "message": {"message_id": 3, "chat": {"id": 777}}}}))
    assert forwarded(agent) == []
    assert any(c["method"] == "answerCallbackQuery" and "Доступа пока нет" in (c.get("text") or "") for c in env.tg.calls)


def test_agent_down_is_reported(env):
    agent = setup()
    agent.down = True
    run(bot.handle_update(dm("/proposals")))
    assert "Facebook-агент сейчас недоступен" in env.tg.calls[-1]["text"]


def test_disabled_means_unknown_command(env):
    agent = setup(enabled=False)
    run(bot.handle_update(dm("/status")))
    assert forwarded(agent) == [] and "Не знаю такой команды" in env.tg.calls[-1]["text"]
    assert "Facebook-агент" not in bot.help_text()


def test_miniapp_proxy(env):
    agent = setup()
    from app.main import app
    token = config.settings.bot_token
    bh = {"X-Telegram-Init-Data": access.sign_init_data(BUYER, token)}
    with TestClient(app) as c:
        me = c.get("/api/me", headers={"X-Init-Data": access.sign_init_data(BUYER, token)}).json()
        assert me["fb_agent"] is True
        page = c.get("/fb/")
        assert page.status_code == 200
        html = page.text
        assert "window.API_BASE = '/fb'" in html and html.index("API_BASE = '/fb'") < html.index("const BASE")
        assert "Facebook · KT Pilot" in html and "‹ KT Pilot" in html and "--bg: #F3F5F8" in html
        assert c.get("/fb/api/me").status_code == 401
        r = c.get("/fb/api/me", headers=bh).json()
        assert r["role"] == "buyer" and "Тимур" in r["name"]
        sent = next(q for q in agent.requests if q.url.path == "/api/me")
        assert sent.headers["x-internal-secret"] == "agent-secret" and sent.headers["x-telegram-init-data"]
        # a body and query pass through
        r = c.post("/fb/api/launch?x=1", headers=bh, json={"geo": "PE"}).json()
        assert r == {"echo": {"geo": "PE"}, "q": "x=1"}
        # previews load as <img> without headers; internal headers never leak back
        img = c.get("/fb/api/creatives/5/preview?t=abc")
        assert img.status_code == 200 and img.headers["content-type"] == "image/png" and "x-secret-internal" not in img.headers
        # only the agent's app and API are reachable
        assert c.post("/fb/internal/tg-update", headers=bh, json={}).status_code == 404
        # no role in KT Pilot: no access to the agent
        stranger = {"X-Telegram-Init-Data": access.sign_init_data({"id": 999, "first_name": "X"}, token)}
        assert c.get("/fb/api/me", headers=stranger).status_code == 403
        agent.down = True
        assert c.get("/fb/").status_code == 503


def test_proxy_off_without_agent(env):
    setup(enabled=False)
    from app.main import app
    with TestClient(app) as c:
        assert c.get("/fb/").status_code == 404
        me = c.get("/api/me", headers={"X-Init-Data": access.sign_init_data(OWNER, config.settings.bot_token)}).json()
        assert me["fb_agent"] is False


def test_setup_commands_include_agent(env, capsys):
    setup()
    from app import setup as tgsetup
    try:
        run(tgsetup.main(dry=True))
    except AttributeError:      # the fake Telegram has no getWebhookInfo; the command list is printed before it
        pass
    out = capsys.readouterr().out
    assert "'status'" in out and "'proposals'" in out and "'invite'" not in out


def test_group_mode_and(env):
    """TEAM_A: the bot also lives in the team group; the agent stays in private chats, the app for anyone the owner gave a role,
    in the team group or not (owner, 2026-10-14)."""
    agent = setup()
    config.settings.group_mode = True
    group = {"message_id": 9, "date": 1, "chat": {"id": -1001000000001, "type": "supergroup"}, "from": BUYER,
             "text": "/status@demo_pilot_bot"}
    run(bot.handle_update({"update_id": 3, "message": group}))
    assert forwarded(agent) == [] and "работают в личке" in env.tg.calls[-1]["text"]
    run(bot.handle_update(dm("/status")))
    assert len(forwarded(agent)) == 1
    from app import api
    from app.main import app
    bh = {"X-Telegram-Init-Data": access.sign_init_data(BUYER, config.settings.bot_token)}
    with TestClient(app) as c:
        assert c.get("/fb/api/me", headers=bh).status_code == 200
        orig = env.tg.handler

        def left(request):
            if request.url.path.endswith("/getChatMember"):
                return httpx.Response(200, json={"ok": True, "result": {"status": "left"}})
            return orig(request)
        from app import telegram
        telegram.transport = httpx.MockTransport(left)
        telegram._client = None
        assert c.get("/fb/api/me", headers=bh).status_code == 200          # left the group, keeps the role
        assert c.get("/api/me", headers={"X-Init-Data": bh["X-Telegram-Init-Data"]}).status_code == 200
        assert not any(x["method"] == "getChatMember" for x in env.tg.calls)
        nobody = {**BUYER, "id": 777000111, "username": "stranger"}
        r = c.get("/api/me", headers={"X-Init-Data": access.sign_init_data(nobody, config.settings.bot_token)})
        assert r.status_code == 403 and "Доступа пока нет" in r.json()["error"]    # no role: still no app
