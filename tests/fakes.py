"""In-memory fakes for Keitaro, Telegram, llm-provider and FBTool (httpx MockTransport)."""
from __future__ import annotations

import copy
import json
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx

from app import semantics as sem

MEASURES = sem.RAW_MEASURES

LANDING_GOOD = """<!doctype html><html><head><title>FitTrack Pro: энергия на тренировке</title>
<script>const domonetkaRaw = '{domonetka}';</script><script src="https://cdn.jsdelivr.net/gh/example-org/pxl-demo/indexPxl.js"></script></head>
<body><h1>Усталость на тренировке мешает жить?</h1><video id="video"><source src="video/video.m3u8"></video>
<div class="comment-card">Отзыв Анны: помогло за неделю</div><div class="comment-card">Отзыв Олега</div>
<p>Скидка -50% только сегодня. Осталось 7 упаковок.</p><div class="timer">10:00</div>
<form action="api.php" method="POST"><input name="name"><input name="phone"><button>Заказать</button></form></body></html>"""

LANDING_WEAK = """<!doctype html><html><head><title>FitTrack Pro</title>
<script src="https://cdn.jsdelivr.net/gh/example-org/pxl-demo/indexPxl.js"></script></head>
<body><h1>FitTrack браслет</h1><p>Фитнес-браслет. Материал натуральный.</p>
<?php echo "<b>цена</b>"; ?>
<script>var headline = "FitTrack браслет";</script>
<form action="api.php" method="POST"><input name="name"><input name="phone"><button>Отправить</button></form></body></html>"""

# VSL like the TEAM_B landers: the video sells, the offer pops up at popup3Start and opens the hidden form
LANDING_VSL = """<!doctype html><html><head><title>CloudVPN</title>
<script src="https://cdn.jsdelivr.net/gh/example-org/pxl-demo/indexPxl.js"></script>
<script>
window.vsConfig = {
  // popup3Start: 120,
  popup3Start: 630,
  popup3Duration: 30,
  ostatok: 7,
  sale: 50
};
</script></head>
<body><h1 class="title">Эксперты молчат об этом способе</h1>
<p class="sub">Досмотрите видео до конца</p>
<div class="vs-player"><video id="vsl" playsinline muted></video><div class="vs-unmute">Нажмите, чтобы включить звук</div></div>
<div class="vs-popup" id="vs-popup3" style="display: none"><p>Скидка 50%! Осталось 7 штук</p><a class="vs-btn" href="#form-wrap22">Заказать</a></div>
<section id="form-wrap22" style="display: none"><form action="api.php" method="POST"><input name="name"><input name="phone"><button>Заказать</button></form></section>
<div class="comment-card">Досмотрела до конца, не пожалела</div>
<script src="vsl.js"></script><script src="https://code.jquery.com/jquery-3.6.0.min.js"></script>
</body></html>"""
VSL_M3U8 = "#EXTM3U\n#EXTINF:325.5,\nseg0.ts\n#EXTINF:325.5,\nseg1.ts\n#EXT-X-ENDLIST\n"
# a minified player shaped like 10438's vsl.js: close button and backdrop call z(!0), z calls j(), j shows the hidden form
VSL_JS = ('let c=document.getElementById("section-video"),l=i("#video",c),d=i(".close",c),f=a("div","vs-popup popup3"),'
          'p=a("div","vs-fakefs");function i(e,t){return t.querySelector(e)}function a(e,t){let i=document.createElement(e);'
          'return i.className=t,i}function H(e){e&&c.appendChild(e)}function j(){c.style.display="none";'
          'let t=document.getElementById("form-wrap22");t&&(t.style.display="block",t.scrollIntoView())}'
          'function z(e=!1){if(p.classList.remove("is-open"),e){j();return}H(f)}'
          'd&&d.addEventListener("click",()=>{l.pause(),z(!0)}),f.addEventListener("click",j),l.addEventListener("ended",j),'
          'p.addEventListener("click",e=>{e.target===p&&(l.pause(),z(!0))}),l.addEventListener("play",function(){H(f)});')

# what the model reads from a player like 10438 (the popup second is deliberately wrong: the code must fix it from vsConfig)
MECHANICS_10438 = {
    "summary": "Видео стартует без звука, нажатие перезапускает его со звуком на весь экран. Крестик, конец ролика или окно "
               "оффера скрывают видео и сразу открывают форму.",
    "video_start": "autoplay_muted", "sound_on": "Нажатие на окно «нажмите, чтобы слушать» перезапускает ролик со звуком",
    "sound_tap_restarts_video": True, "fullscreen_player": True, "resume_from_last_time": True, "form_visible_at_load": False,
    "form_opens_on": [{"trigger": "close_video", "sec": None, "note": "крестик или клик мимо видео"},
                      {"trigger": "video_end", "sec": None, "note": "конец ролика"},
                      {"trigger": "time", "sec": 5, "note": "клик по окну оффера"},
                      {"trigger": "teleport", "sec": None, "note": "неизвестный тип"}],
    "offer_popup": {"at_sec": 5, "shown_for_sec": 15, "needs_sound": True},
    "progress_bar": "fake_fast_start", "other_mechanics": ["Таймер 10 минут у формы"],
    "metrics_notes": ["p ставится почти всем из-за беззвучного автозапуска, начало просмотра показывает u",
                      "форму видят и те, кто закрыл видео до оффера"]}


def _facts() -> list[dict]:
    """Synthetic clicks aggregated per day for 14 days: two buyers, three campaigns, a few offers and placements."""
    t = sem.today()
    rows = []
    specs = [
        # campaign, group, stream, offer, placement, ad, clicks/day, cr, approve, payout, cpc
        (2, 4, 5, 419, "Instagram_Reels", "111", 900, 0.030, 0.12, 23, 0.03),
        (2, 4, 5, 438, "Instagram_Reels", "111", 600, 0.011, 0.19, 23, 0.03),
        (2, 4, 5, 458, "Facebook_Mobile_Feed", "112", 500, 0.004, 0.10, 23, 0.03),
        (2, 4, 5, 458, "an", "112", 200, 0.0, 0.0, 23, 0.02),
        (99, 5, 224, 505, "Instagram_Feed", "221", 150, 0.02, 0.1, 23, 0.03),
        (99, 5, 224, 506, "Instagram_Feed", "221", 150, 0.02, 0.1, 23, 0.03),
        (88, 4, 126, 522, "Instagram_Reels", "331", 700, 0.018, 0.1, 50, 0.03),
    ]
    names = {2: "UZ // FitTrack [TEAM_A]", 99: "DE // SmartWatch [BUYER2]", 88: "US // CloudVPN [TEAM_A]"}
    gnames = {4: "TEAM_A", 5: "BUYER2"}
    onames = {419: "FitTrack Pro A", 438: "FitTrack Pro B", 458: "FitTrack Pro C", 505: "SmartWatch X1",
              506: "SmartWatch X2", 522: "CloudVPN Annual"}
    for d in range(14):
        day = t - timedelta(days=d)
        for (cid, gid, sid, oid, pl, ad, cl, cr, ap, pay, cpc) in specs:
            conv = round(cl * cr)
            sales = round(conv * ap) if d >= 2 else 0
            rej = round(conv * (1 - ap)) if d >= 2 else round(conv * 0.3)
            leads = max(0, conv - sales - rej)
            rows.append({
                "campaign_id": cid, "campaign": names[cid], "campaign_group_id": gid, "campaign_group": gnames[gid],
                "stream_id": sid, "offer_id": oid, "offer": onames[oid], "country": "Uzbekistan",
                "country_code": "UZ", "sub_id_3": pl, "sub_id_6": ad, "sub_id_2": f"fb camp {cid}",
                "sub_id_4": f"acc{cid}", "sub_id_8": "832355259422470", "day": str(day), "hour": "10",
                "clicks": cl, "campaign_unique_clicks": int(cl * 0.5), "conversions": conv, "leads": leads,
                "sales": sales, "rejected": rej, "sale_revenue": sales * pay, "lead_revenue": leads * pay,
                "revenue": (sales + leads) * pay, "cost": round(cl * cpc, 4), "bots": int(cl * 0.01),
            })
    return rows


class FakeKeitaro:
    def __init__(self):
        self.facts = _facts()
        self.groups = [{"id": 4, "name": "TEAM_A", "position": 0, "type": "campaigns"},
                       {"id": 5, "name": "BUYER2", "position": 0, "type": "campaigns"}]
        self.campaigns = [
            {"id": 2, "name": "UZ // FitTrack [TEAM_A]", "group_id": 4, "state": "active", "alias": "a2"},
            {"id": 88, "name": "US // CloudVPN [TEAM_A]", "group_id": 4, "state": "active", "alias": "a88"},
            {"id": 99, "name": "DE // SmartWatch [BUYER2]", "group_id": 5, "state": "active", "alias": "a99"},
            {"id": 56, "name": "demo test campaign", "group_id": 0, "state": "active", "alias": "a56"},
        ]
        self.offers = [{"id": i, "name": n, "group": g, "affiliate_network_id": 1, "payout_value": 23,
                        "state": "active", "offer_type": "local", "local_path": f"/lander/o{i}/index.php"} for i, n, g in [
            (419, "FitTrack Pro A", "TEAM_A"), (438, "FitTrack Pro B", "TEAM_A"), (458, "FitTrack Pro C", "TEAM_A"),
            (505, "SmartWatch X1", "BUYER2"), (506, "SmartWatch X2", "BUYER2"), (522, "CloudVPN Annual", "TEAM_A"), (242, "Fallback Offer", "TEAM_A"),
            (600, "Новый оффер BUYER2", "BUYER2")]]
        self.streams = {
            5: {"id": 5, "campaign_id": 2, "name": "Основа", "type": "regular", "state": "active", "position": 1,
                "weight": 100, "filters": [{"name": "country", "mode": "accept", "payload": ["UZ"]},
                                           {"name": "sub_id_8", "mode": "accept", "payload": ["1", "2", "3"]}],
                "offers": [{"offer_id": 419, "share": 40, "state": "active"},
                           {"offer_id": 438, "share": 30, "state": "active"},
                           {"offer_id": 458, "share": 30, "state": "active"},
                           {"offer_id": 3, "share": 0, "state": "disabled"}]},
            6: {"id": 6, "campaign_id": 2, "name": "Замыкающий", "type": "default", "state": "active", "position": 3,
                "weight": 0, "filters": [], "offers": [{"offer_id": 242, "share": 100, "state": "active"}]},
            224: {"id": 224, "campaign_id": 99, "name": "Основа", "type": "regular", "state": "active", "position": 1,
                  "weight": 100, "filters": [], "offers": [{"offer_id": 505, "share": 50, "state": "active"},
                                                           {"offer_id": 506, "share": 50, "state": "active"}]},
            126: {"id": 126, "campaign_id": 88, "name": "Основа", "type": "regular", "state": "active",
                  "position": 1, "weight": 100, "filters": [],
                  "offers": [{"offer_id": 522, "share": 100, "state": "active"}]},
        }
        self.requests: list[dict] = []
        self.puts: list[dict] = []
        self.fail_put_verify = False
        self.files = {419: {"index.php": LANDING_GOOD, "files/a.jpg": "", "files/b.jpg": "", "files/dynamic-comments.js": ""},
                      458: {"index.php": LANDING_WEAK, "files/a.jpg": ""},
                      522: {"index.php": LANDING_VSL, "video/video.m3u8": VSL_M3U8, "video/seg0.ts": "", "video/seg1.ts": "",
                            "vsl.js": VSL_JS}}
        self.eng_facts: list[dict] = []          # rows with sub_id_15 / 16 / 19 for engagement reports
        self.fail_update_file = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/admin_api/v1", 1)[-1]
        body = json.loads(request.content or b"null") if request.content else None
        self.requests.append({"method": request.method, "path": path, "body": body})
        m = request.method
        if m == "GET" and path == "/campaigns":
            return httpx.Response(200, json=self.campaigns)
        if m == "GET" and path.startswith("/campaigns/") and path.endswith("/streams"):
            cid = int(path.split("/")[2])
            return httpx.Response(200, json=[copy.deepcopy(s) for s in self.streams.values() if s["campaign_id"] == cid])
        if m == "GET" and path.startswith("/campaigns/"):
            cid = int(path.split("/")[2])
            return httpx.Response(200, json=next(c for c in self.campaigns if c["id"] == cid))
        if m == "POST" and path.startswith("/campaigns/") and path.split("/")[-1] in ("enable", "disable"):
            cid = int(path.split("/")[2])
            for c in self.campaigns:
                if c["id"] == cid:
                    c["state"] = "active" if path.endswith("enable") else "disabled"
            return httpx.Response(200, json={"success": True})
        if m == "GET" and path == "/groups":
            return httpx.Response(200, json=self.groups)
        if m == "GET" and path == "/offers":
            return httpx.Response(200, json=self.offers)
        if path.startswith("/offers/"):
            return self.offer_route(m, path, request, body)
        if m == "GET" and path == "/affiliate_networks":
            return httpx.Response(200, json=[{"id": 1, "name": "DemoNetwork"}])
        if path.startswith("/streams/"):
            parts = path.split("/")
            sid = int(parts[2])
            s = self.streams.get(sid)
            if not s:
                return httpx.Response(404, json={"error": "not found"})
            if m == "GET":
                return httpx.Response(200, json=copy.deepcopy(s))
            if m == "PUT":
                self.puts.append({"stream_id": sid, "body": body})
                if "offers" in body:
                    s["offers"] = [dict(o) for o in body["offers"]]
                    if self.fail_put_verify:
                        s["offers"][0]["share"] += 1
                return httpx.Response(200, json=copy.deepcopy(s))
            if m == "POST" and parts[-1] in ("enable", "disable"):
                s["state"] = "active" if parts[-1] == "enable" else "disabled"
                return httpx.Response(200, json={"success": True})
        if m == "POST" and path == "/report/build":
            return httpx.Response(200, json=self.report(body))
        if m == "POST" and path == "/conversions/log":
            return httpx.Response(200, json={"rows": [{"status": "lead", "campaign": "UZ // FitTrack [TEAM_A]",
                                                       "offer": "FitTrack Pro A", "sub_id_3": "Instagram_Reels",
                                                       "postback_datetime": "2026-09-23 10:00:00", "revenue": 23}]})
        return httpx.Response(404, json={"error": f"no route {m} {path}"})

    def offer_route(self, m: str, path: str, request: httpx.Request, body):
        parts = path.split("/")
        oid = int(parts[2])
        o = next((x for x in self.offers if x["id"] == oid), None)
        if not o:
            return httpx.Response(404, json={"error": "offer not found"})
        op = parts[3] if len(parts) > 3 else ""
        files = self.files.setdefault(oid, {})
        if m == "GET" and not op:
            return httpx.Response(200, json=copy.deepcopy(o))
        if m == "PUT" and not op:
            o.update(body or {})
            return httpx.Response(200, json=copy.deepcopy(o))
        if m == "GET" and op == "get_structure":
            return httpx.Response(200, json=[{"name": p, "type": "file", "path": p, "ext": p.rsplit(".", 1)[-1],
                                              "size": len(v)} for p, v in files.items()])
        if m == "GET" and op == "get_file":
            fp = parse_qs(urlsplit(str(request.url)).query).get("path", [""])[0]
            if fp not in files:
                return httpx.Response(404, json={"error": "no file"})
            return httpx.Response(200, json={"data": files[fp]})
        if m == "PUT" and op == "update_file":
            if self.fail_update_file:
                return httpx.Response(500, json={"error": "disk full"})
            files[body["path"]] = body["data"]
            return httpx.Response(200, json={"path": "/var/www/keitaro/lander/x/" + body["path"]})
        if m == "POST" and op == "clone":
            nid = max(x["id"] for x in self.offers) + 1
            self.offers.append({**copy.deepcopy(o), "id": nid, "name": o["name"] + " Copy #1",
                                "local_path": f"/lander/o{nid}/index.php"})
            self.files[nid] = dict(files)
            return httpx.Response(200, json=[copy.deepcopy(self.offers[-1])])
        if m == "DELETE" and op == "archive":
            o["state"] = "deleted"
            return httpx.Response(200, json=[copy.deepcopy(o)])
        return httpx.Response(404, json={"error": f"no route {m} {path}"})

    def report(self, body: dict) -> dict:
        f = date.fromisoformat(body["range"]["from"])
        to = date.fromisoformat(body["range"]["to"])
        facts = self.facts
        if any(d in ("sub_id_15", "sub_id_16", "sub_id_19") for d in body.get("dimensions") or []):
            facts = self.eng_facts
        rows = [r for r in facts if f <= date.fromisoformat(r["day"]) <= to]
        for flt in body.get("filters") or []:
            rows = [r for r in rows if _match(r, flt)]
        dims = body.get("dimensions") or []
        groups: dict[tuple, dict] = {}
        for r in rows:
            key = tuple(r.get(d) for d in dims)
            g = groups.setdefault(key, {**{d: r.get(d) for d in dims}, **{m: 0 for m in MEASURES}})
            for m in MEASURES:
                g[m] += r.get(m, 0)
        out = list(groups.values())
        for s in reversed(body.get("sort") or []):
            out.sort(key=lambda x: (x.get(s["name"]) is None, x.get(s["name"]) or 0), reverse=s["order"] == "DESC")
        return {"rows": out[: body.get("limit") or 1000], "total": len(out)}


def _match(r: dict, flt: dict) -> bool:
    name, op, val = flt["name"], flt["operator"], flt.get("expression")
    v = r.get(name)
    if op == "EQUALS":
        return str(v) == str(val)
    if op == "NOT_EQUAL":
        return str(v) != str(val)
    if op == "IN_LIST":
        return str(v) in {str(x) for x in val}
    if op == "NOT_IN_LIST":
        return str(v) not in {str(x) for x in val}
    if op == "CONTAINS":
        return str(val).lower() in str(v).lower()
    return True


class FakeTelegram:
    def __init__(self):
        self.calls: list[dict] = []
        self.next_id = 1000

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        if "/file/" in request.url.path:
            return httpx.Response(200, content=b"\x89PNGfake")
        body = json.loads(request.content or b"{}")
        self.calls.append({"method": method, **body})
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 9000000001, "username": "demo_pilot_bot"}})
        if method == "sendMessage":
            self.next_id += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_id": self.next_id,
                                                                    "chat": {"id": body["chat_id"]}}})
        if method == "getChatMember":
            return httpx.Response(200, json={"ok": True, "result": {"status": "member"}})
        if method == "getFile":
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "photos/a.png", "file_size": 10}})
        return httpx.Response(200, json={"ok": True, "result": True})

    def texts(self, method: str = "editMessageText") -> list[str]:
        return [c.get("text", "") for c in self.calls if c["method"] == method]


class FakeLLM:
    """Scripted model: each script item is a function(messages) -> message dict."""

    def __init__(self):
        self.script: list = []
        self.requests: list[dict] = []
        # page mechanics requests (reading a player's scripts) are answered separately, without using the script
        self.mech_requests: list[dict] = []
        self.mechanics: dict | str = MECHANICS_10438

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if str(body["messages"][0].get("content") or "").startswith("Ты разбираешь устройство"):
            self.mech_requests.append(body)
            content = self.mechanics if isinstance(self.mechanics, str) else json.dumps(self.mechanics, ensure_ascii=False)
            return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": content}}],
                                             "model": body["model"], "usage": {"prompt_tokens": 100, "completion_tokens": 20}})
        self.requests.append(body)
        step = self.script.pop(0) if self.script else (lambda msgs: {"content": "Готово."})
        msg = step(body["messages"])
        msg.setdefault("role", "assistant")
        return httpx.Response(200, json={"choices": [{"message": msg}], "model": body["model"],
                                         "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cost": 0.0001}})


def tool_call(name: str, args: dict, cid: str = "c1") -> dict:
    return {"content": "", "tool_calls": [{"id": cid, "type": "function",
                                           "function": {"name": name, "arguments": json.dumps(args)}}]}


class FakeFBTool:
    def __init__(self):
        self.calls: list[dict] = []
        self.left = 100

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        q = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        self.calls.append({"method": method, **{k: v for k, v in q.items() if k != "key"}})
        self.left -= 1
        if method == "get-accounts":
            return httpx.Response(200, json={"0": {"id": "18965071", "name": "Acc One", "status": "1",
                                                   "access_token": "SECRET"},
                                             "1": {"id": "18829727", "name": "Acc Two", "status": "Checkpoint",
                                                   "access_token": "SECRET2"}, "requestsLeft": self.left})
        if method == "get-statistics":
            t = sem.today()
            return httpx.Response(200, json={"requestsLeft": self.left, "data": [{
                "account_id": "2188217118420154", "currency": "USD", "name": "121 - ASP18", "ads": {"data": [
                    {"id": "111", "name": "Ad 111", "status": "ACTIVE", "effective_status": "ACTIVE",
                     "creative": {"url_tags": "?buyer=acc2&pxl=832355259422470&ad={{ad.id}}", "thumbnail_url": "x"},
                     "adset": {"id": "a1", "name": "Adset 1", "effective_status": "ACTIVE"},
                     "campaign": {"id": "c1", "name": "Uz dia", "effective_status": "ACTIVE"},
                     "insights": {"data": [{"date_start": str(t), "spend": "50.5", "impressions": "10000",
                                            "clicks": "900", "actions": [{"action_type": "link_click",
                                                                          "value": "800"}]},
                                           {"date_start": str(t - timedelta(days=1)), "spend": "40",
                                            "impressions": "9000", "clicks": "700",
                                            "actions": [{"action_type": "link_click", "value": "650"}]}]}},
                    {"id": "999", "name": "Ad rejected", "status": "ACTIVE", "effective_status": "DISAPPROVED",
                     "creative": {"url_tags": "?buyer=x"}, "adset": {"id": "a9", "name": "Adset 9"},
                     "campaign": {"id": "c9", "name": "Other"}}]}}]})
        if method == "status":
            return httpx.Response(200, json={"success": True, "requestsLeft": self.left})
        return httpx.Response(200, json={"requestsLeft": self.left})
