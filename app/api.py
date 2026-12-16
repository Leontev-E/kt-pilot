"""HTTP API for the Mini App. Every request carries Telegram initData (validated server-side)."""
from __future__ import annotations

import asyncio
import csv
import io
import secrets
import time

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import Response

from . import access, actions, agent, analytics, bridge, config, db, fbagent, fbtool, keitaro, llm, notifications, providers, telegram
from . import semantics as sem
from .tools import DEFAULT_METRICS, save_report

router = APIRouter(prefix="/api")
_downloads: dict[str, tuple[float, str, bytes]] = {}
_jobs: dict[str, dict] = {}
_problems_cache: dict[str, tuple[float, list]] = {}
_tasks: set = set()


class Who:
    def __init__(self, user: dict, scope: access.Scope, start: str = ""):
        self.user, self.scope, self.start = user, scope, start


async def who(request: Request, x_init_data: str = Header(default="")) -> Who:
    tg = access.validate_init_data(x_init_data, config.settings.bot_token)
    if tg is None and config.settings.dev_mode:
        dev = request.headers.get("x-dev-user")
        if dev and dev.lstrip("-").isdigit():
            tg = {"id": int(dev), "first_name": "Dev", "_start_param": ""}
    if tg is None:
        raise HTTPException(401, "Откройте приложение из Telegram")
    user = access.touch_user(tg)
    scope = access.scope_for(user["tg_id"])
    # the role the owner gave is the whole check: a buyer need not sit in the team group (owner, 2026-10-14 - a buyer
    # granted access was turned away with «только участникам группы команды»)
    if not scope.active:
        raise HTTPException(403, "Доступа пока нет. Напишите боту в группе, овнер выдаст роль.")
    return Who(user, scope, tg.get("_start_param", ""))


_web_version = {"v": None}


def web_version() -> str:
    """Asset version from index.html (?v=N): the app reloads itself when it runs an older build."""
    if _web_version["v"] is None:
        import os
        import re
        try:
            html = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web", "index.html"),
                        encoding="utf-8").read()
            m = re.search(r"app\.js\?v=(\w+)", html)
            _web_version["v"] = m.group(1) if m else ""
        except OSError:
            _web_version["v"] = ""
    return _web_version["v"]


def _owner(w: Who) -> None:
    if not w.scope.all:
        raise HTTPException(403, "Только для овнера")


# ---------------------------------------------------------------- profile and dictionaries

@router.get("/me")
async def me(w: Who = Depends(who)):
    tracker_ok = True
    try:
        names = await keitaro.group_names()
    except keitaro.KeitaroError:
        names = {}
        tracker_ok = False
    groups = sorted(names) if w.scope.all else sorted(w.scope.groups)
    s = config.settings
    bot_user = telegram.bot_username or s.bot_username
    return {"user": {"id": w.user["tg_id"], "name": access.display_name(w.user),
                     "first_name": w.user.get("first_name"), "role": w.scope.role,
                     "role_label": access.ROLES.get(w.scope.role)},
            "groups": [{"id": g, "name": access.group_label(g, names.get(g, f"#{g}")),
                        "owner": g in access.owner_groups()} for g in groups],
            "can": {"write": w.scope.can_write, "approve": w.scope.can_approve, "owner": w.scope.all},
            "write_enabled": db.setting_bool("write_enabled"), "fb": fbtool.enabled(), "fb_agent": fbagent.active(),
            "fb_launch": bridge.enabled(), "bulka": providers.bulka_enabled(),
            "bulka_ui_url": s.bulka_ui_url,
            "fb_default_provider": providers.default_provider(),
            "fb_pending": (db.one("SELECT COUNT(*) AS n FROM fb_proposals WHERE status='pending'") or {}).get("n", 0),
            "tracker_ok": tracker_ok,
            "capabilities": {
                "tracker": keitaro.enabled(),
                "llm": bool(s.llm_key or llm.is_local_base(s.llm_base)),
                "fbtool": fbtool.enabled(),
                "bridge": bridge.enabled(),
                "bulka": providers.bulka_enabled(),
                "fb_agent": fbagent.active(),
            },
            "bot": bot_user, "start": w.start, "team": s.team_name,
            "llm_model": s.llm_model, "timezone": s.tz,
            "web_version": web_version(), "group_mode": s.group_mode,
            "notify": access.notify_enabled(w.user), "notifications": notifications.preference_view(w.user["tg_id"]),
            "digest_hour": db.get_setting("digest_hour") or str(s.digest_hour),
            "group": bool(db.group_chat_id()), "group_title": db.get_setting("group_title", "")}


@router.post("/me/notify")
async def me_notify(body: dict, w: Who = Depends(who)):
    uid = w.user['tg_id']
    changes = {key: body[key] for key in notifications.PREFERENCE_KEYS if key in body}
    if any(value is not None and type(value) is not bool for value in changes.values()):
        raise HTTPException(422, 'Укажите true, false или null для сброса настройки')
    if 'on' in body or not changes:
        access.set_notify(uid, bool(body.get('on')))
    if changes:
        notifications.update_preferences(uid, changes)
    return {'notify': access.notify_enabled(access.get_user(uid)),
            'notifications': notifications.preference_view(uid)}


@router.get("/meta")
async def meta(w: Who = Depends(who)):
    return {"dimensions": [{"key": k, "label": v[1]} for k, v in sem.DIMENSIONS.items()],
            "metrics": [{"key": k, "label": v[0], "kind": v[1], "help": sem.METRIC_HELP.get(k, "")}
                        for k, v in sem.METRICS.items()],
            "presets": [{"key": k, "label": v} for k, v in sem.PRESETS.items()],
            "default_metrics": DEFAULT_METRICS, "min_clicks": analytics.min_clicks(),
            "placements": sem.PLACEMENTS}


# ---------------------------------------------------------------- dashboards

@router.get("/summary")
async def summary(period: str = "yesterday", w: Who = Depends(who)):
    s = await analytics.summary(w.scope, period)
    s["problems"] = await _problems(w.scope)
    if fbtool.enabled():
        ov = fbtool.account_overview()
        s["fb"] = {"active": ov["active"], "total": ov["total"], "ad_issues": len(ov["ad_issues"]),
                   "synced_at": ov["synced_at"]}
    return s


async def _problems(scope: access.Scope) -> list:
    key = f"{scope.role}:{sorted(scope.groups)}"
    hit = _problems_cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    probs = await analytics.find_problems(scope)
    _problems_cache[key] = (time.time() + 300, probs)
    return probs


@router.get("/problems")
async def problems(w: Who = Depends(who)):
    return {"problems": await _problems(w.scope)}


@router.get("/bundles")
async def bundles(period: str = "7d", buyer: str = "", search: str = "", w: Who = Depends(who)):
    filters = []
    if buyer:
        filters.append({"field": "buyer", "op": "in", "value": [int(x) for x in buyer.split(",") if x.isdigit()]})
    res = await analytics.bundles(w.scope, period, filters, limit=400)
    if search:
        s = search.lower()
        res["rows"] = [r for r in res["rows"] if s in f"{r.get('campaign')} {r.get('offer')} {r.get('country')}".lower()]
    return res


@router.get("/campaign/{campaign_id}")
async def campaign(campaign_id: int, period: str = "7d", w: Who = Depends(who)):
    res = await analytics.compare_offers(w.scope, campaign_id, period)
    if res.get("error"):
        raise HTTPException(404, res["error"])
    names = await keitaro.group_names()
    res["campaign"]["buyer"] = names.get(int(res["campaign"].get("group_id") or 0), "Без группы")
    return res


@router.get("/quality")
async def quality(period: str = "7d", w: Who = Depends(who)):
    return await analytics.data_quality(w.scope, period)


# ---------------------------------------------------------------- reports

@router.post("/report")
async def report(body: dict, w: Who = Depends(who)):
    if not isinstance(body, dict):
        raise HTTPException(400, "Ожидался JSON-объект")
    try:
        raw_dims = body.get("dims") or []
        if not isinstance(raw_dims, list):
            raise ValueError("dims must be a list")
        dims = [d for d in raw_dims if isinstance(d, str) and d in sem.DIMENSIONS][:3]
        raw_filters = body.get("filters") or []
        if not isinstance(raw_filters, list):
            raise ValueError("filters must be a list")
        limit = max(1, min(int(body.get("limit") or 100), 200))
        min_clicks = max(0, int(body.get("min_clicks") or 0))
    except (TypeError, ValueError):
        raise HTTPException(400, "Некорректные параметры отчёта") from None
    return await analytics.run_report(w.scope, dims, str(body.get("period") or "7d"), raw_filters,
                                      str(body.get("sort_by") or "clicks"), str(body.get("sort_dir") or "desc"),
                                      limit, min_clicks)


@router.get("/report/{rid}")
async def saved_report(rid: str, w: Who = Depends(who)):
    r = db.one("SELECT * FROM reports WHERE id=?", (rid,))
    if not r:
        raise HTTPException(404, "Отчёт не найден")
    spec = db.jload(r["spec"], {})
    res = await analytics.run_report(w.scope, spec.get("dims") or [], spec.get("period") or "7d",
                                     spec.get("filters") or [], spec.get("sort_by") or "clicks",
                                     spec.get("sort_dir") or "desc", 200)
    return {"id": rid, "title": r["title"], "spec": spec, "saved": bool(r["saved"]), "schedule": r["schedule"],
            "result": res}


@router.get("/reports")
async def reports(w: Who = Depends(who)):
    rows = db.q("SELECT * FROM reports WHERE saved=1 AND (user_id=? OR ?) ORDER BY created_at DESC",
                (w.user["tg_id"], 1 if w.scope.all else 0))
    return {"reports": [{"id": r["id"], "title": r["title"], "spec": db.jload(r["spec"], {}),
                         "schedule": r["schedule"], "mine": r["user_id"] == w.user["tg_id"]} for r in rows]}


@router.post("/reports")
async def save(body: dict, w: Who = Depends(who)):
    spec = body.get("spec") or {}
    spec["dims"] = [d for d in (spec.get("dims") or []) if d in sem.DIMENSIONS][:3]
    sched = body.get("schedule") or None
    if sched:
        try:
            hh, mm = (int(x) for x in str(sched).split(":")[:2])
            sched = f"{hh:02d}:{mm:02d}"
        except ValueError:
            raise HTTPException(400, "Время в формате ЧЧ:ММ") from None
    spec["where"] = body.get("where") or "group"
    rid = save_report(w.user["tg_id"], (body.get("title") or "Отчёт")[:80], spec, saved=True, schedule=sched)
    return {"id": rid}


@router.delete("/reports/{rid}")
async def delete_report(rid: str, w: Who = Depends(who)):
    r = db.one("SELECT user_id FROM reports WHERE id=?", (rid,))
    if not r:
        raise HTTPException(404, "Отчёт не найден")
    if r["user_id"] != w.user["tg_id"] and not w.scope.all:
        raise HTTPException(403, "Можно удалить только свой отчёт")
    db.exe("UPDATE reports SET saved=0, schedule=NULL WHERE id=?", (rid,))
    return {"ok": True}


@router.post("/export")
async def export(body: dict, w: Who = Depends(who)):
    dims = [d for d in (body.get("dims") or []) if d in sem.DIMENSIONS][:3]
    res = await analytics.run_report(w.scope, dims, body.get("period") or "7d", body.get("filters") or [],
                                     body.get("sort_by") or "clicks", body.get("sort_dir") or "desc", 200)
    metrics = [m for m in (body.get("metrics") or DEFAULT_METRICS) if m in sem.METRICS]
    buf = io.StringIO()
    wr = csv.writer(buf, delimiter=";")
    wr.writerow([sem.DIMENSIONS[d][1] for d in dims] + [sem.METRICS[m][0] for m in metrics])
    for r in res["rows"]:
        wr.writerow([r.get(d + "_label") for d in dims] +
                    [("" if r.get(m) is None else str(r.get(m)).replace(".", ",")) for m in metrics])
    token = secrets.token_urlsafe(16)
    name = f"kt-pilot-{res['period']['from']}-{res['period']['to']}.csv"
    _downloads[token] = (time.time() + 600, name, ("﻿" + buf.getvalue()).encode("utf-8"))
    for k in [k for k, v in _downloads.items() if v[0] < time.time()]:
        _downloads.pop(k, None)
    return {"url": f"{config.settings.public_url}/dl/{token}", "file_name": name}


def download(token: str) -> Response:
    item = _downloads.get(token)
    if not item or item[0] < time.time():
        raise HTTPException(404, "Ссылка устарела, выгрузите заново")
    return Response(item[2], media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{item[1]}"',
                             "Access-Control-Allow-Origin": "https://web.telegram.org"})


# ---------------------------------------------------------------- AI chat (async jobs with progress)

INTERRUPTED_ANSWER = "Ответ прерван перезапуском сервиса. Отправьте вопрос ещё раз."


def _save_job(job: dict) -> None:
    db.exe("INSERT INTO ask_jobs(id,user_id,conv_id,payload,updated_at) VALUES (?,?,?,?,?) "
           "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at",
           (job["id"], job["user"], job["conv_id"], db.jdump(job), db.now()))


def _job_error(job: dict, message: str) -> None:
    job["status"], job["error"] = "error", message
    agent.add_message(job["conv_id"], "assistant", message, {"error": True, "job_id": job["id"]})
    _save_job(job)


def _load_job(job_id: str, user_id: int | None = None) -> dict | None:
    job = _jobs.get(job_id)
    if job:
        return job if user_id is None or job["user"] == user_id else None
    row = db.one("SELECT * FROM ask_jobs WHERE id=?", (job_id,))
    if not row or (user_id is not None and row["user_id"] != user_id):
        return None
    job = db.jload(row["payload"], {})
    if job.get("status") == "running":
        # This process has no task for a persisted running job. Never silently replay AI tools.
        _job_error(job, INTERRUPTED_ANSWER)
    _jobs[job_id] = job
    return job


def recover_jobs(user_id: int | None = None) -> None:
    rows = db.q("SELECT id FROM ask_jobs" + (" WHERE user_id=?" if user_id is not None else ""),
                (user_id,) if user_id is not None else ())
    for row in rows:
        _load_job(row["id"], user_id)


async def stop_jobs() -> None:
    """Graceful shutdown records interrupted jobs before closing the application."""
    tasks = list(_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


@router.post("/ask")
async def ask(body: dict, w: Who = Depends(who)):
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "Пустой вопрос")
    conv_id = body.get("conv_id")
    if conv_id:
        try:
            agent.validate_conversation(str(conv_id), w.scope, "app")
        except ValueError as e:
            raise HTTPException(404, str(e)) from None
    running = _running(w.user["tg_id"])
    if running:
        # one answer at a time: tell the app which job to follow instead of failing
        j = running[0]
        return {"busy": True, "job_id": j["id"], "conv_id": j["conv_id"], "text": j.get("text", "")}
    conv_id = conv_id or agent.new_conv("app", None, w.user["tg_id"], text)
    job_id = secrets.token_hex(6)
    job = {"id": job_id, "user": w.user["tg_id"], "status": "running", "progress": [], "conv_id": conv_id,
           "created": time.time(), "text": text[:300]}
    _jobs[job_id] = job
    _save_job(job)

    async def progress(label: str):
        job["progress"].append(label)
        _save_job(job)

    async def work():
        try:
            ans = await agent.ask_with_deadline(w.scope, w.user, text, surface="app", conv_id=conv_id,
                                                progress=progress)
            job["answer"] = await _answer_payload(ans.text, ans.reports, ans.actions, ans.clarify,
                                                  winner_jobs=getattr(ans, "winner_jobs", []),
                                                  copy_jobs=getattr(ans, "copy_jobs", []),
                                                  user_id=w.user["tg_id"])
            job["status"] = "error" if ans.error else "done"
            if ans.error:
                job["error"] = ans.text
        except asyncio.CancelledError:
            _job_error(job, INTERRUPTED_ANSWER)
            raise
        except Exception as e:  # noqa: BLE001
            _job_error(job, "Не получилось ответить, попробуйте ещё раз")
            db.audit(w.user["tg_id"], "app_ask_error", {"error": repr(e)[:400]})
        finally:
            _save_job(job)

    t = asyncio.create_task(work())
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    for k in [k for k, j in _jobs.items() if j["created"] < time.time() - 3600]:
        _jobs.pop(k, None)
    return {"job_id": job_id, "conv_id": conv_id}


def _report_refs(ids: list) -> list[dict]:
    """[{id, title}] for answer buttons, one per title (the latest wins)."""
    out: dict[str, dict] = {}
    for rid in ids or []:
        r = db.one("SELECT id, title FROM reports WHERE id=?", (rid,))
        if r:
            out[r["title"] or "Отчёт"] = {"id": r["id"], "title": r["title"] or "Отчёт"}
    return list(out.values())[-3:]


def _winner_refs(ids, user_id: int | None) -> list[dict]:
    """Resolve persisted job IDs under the reader's current permissions."""
    import re
    from . import winner_launches as W
    if user_id is None or not isinstance(ids, (list, tuple)):
        return []
    result, seen = [], set()
    for jid in ids[:12]:
        if not isinstance(jid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", jid) or jid in seen:
            continue
        seen.add(jid)
        try:
            job = W.public(user_id, jid)
        except W.WinnerError:
            continue
        result.append({"id": jid, "status": job.get("status"), "campaign_name": job.get("campaign_name")})
    return result


def _copy_refs(ids, user_id: int | None) -> list[dict]:
    """Recheck ownership and current permissions for saved campaign-copy links."""
    import re
    from . import campaign_copies as C
    if user_id is None or not isinstance(ids,(list,tuple)):return []
    result=[];seen=set()
    for jid in ids[:12]:
        if not isinstance(jid,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',jid) or jid in seen:continue
        seen.add(jid)
        try:job=C.public(user_id,jid)
        except C.CopyError:continue
        result.append({k:job.get(k) for k in ('id','status','campaign_name','source_campaign_name')})
    return result


async def _answer_payload(text: str, reports: list, acts: list, clarify, *,
                          winner_jobs=None, copy_jobs=None, user_id: int | None = None) -> dict:
    return {"html": telegram.sanitize(text), "reports": _report_refs(reports),
            "actions": [await actions.describe(a) for a in (actions.get(x) for x in acts)
                        if a and await actions.receipt_visible(a, user_id)],
            "clarify": clarify, "winner_jobs": _winner_refs(winner_jobs, user_id),
            "copy_jobs": _copy_refs(copy_jobs,user_id)}


def _running(uid: int, conv_id: str | None = None) -> list[dict]:
    recover_jobs(uid)
    return [j for j in _jobs.values() if j["user"] == uid and j["status"] == "running"
            and (conv_id is None or j["conv_id"] == conv_id)]


@router.get("/ask/active")
async def ask_active(w: Who = Depends(who)):
    return {"jobs": [{"job_id": j["id"], "conv_id": j["conv_id"], "progress": j["progress"], "text": j.get("text", "")}
                     for j in _running(w.user["tg_id"])]}


@router.get("/ask/{job_id}")
async def ask_status(job_id: str, w: Who = Depends(who)):
    job = _load_job(job_id, w.user["tg_id"])
    if not job or job["user"] != w.user["tg_id"]:
        raise HTTPException(404, "Задача не найдена")
    result = {k: v for k, v in job.items() if k != "user"}
    if isinstance(result.get("answer"), dict) and result["answer"].get("winner_jobs"):
        result["answer"] = {**result["answer"], "winner_jobs": _winner_refs(
            [ref.get("id") for ref in result["answer"]["winner_jobs"] if isinstance(ref, dict)],
            w.user["tg_id"])}
    if isinstance(result.get('answer'),dict) and result['answer'].get('copy_jobs'):
        result['answer']={**result['answer'],'copy_jobs':_copy_refs(
            [ref.get('id') for ref in result['answer']['copy_jobs'] if isinstance(ref,dict)],w.user['tg_id'])}
    return result


@router.get("/conversations")
async def conversations(w: Who = Depends(who)):
    rows = db.q("SELECT id, title, updated_at, surface FROM conversations WHERE user_id=? "
                "ORDER BY updated_at DESC LIMIT 30", (w.user["tg_id"],))
    return {"conversations": rows}


@router.get("/conversations/{cid}")
async def conversation(cid: str, w: Who = Depends(who)):
    c = db.one("SELECT * FROM conversations WHERE id=?", (cid,))
    if not c or c["user_id"] != w.user["tg_id"]:
        raise HTTPException(404, "Разговор не найден")
    pend = _running(w.user["tg_id"], cid)
    out = []
    for m in db.q("SELECT role, content, meta FROM messages WHERE conv_id=? ORDER BY id", (cid,)):
        meta = db.jload(m["meta"], {})
        if m["role"] == "assistant":
            out.append({"role": "assistant", **(await _answer_payload(m["content"], meta.get("reports", []),
                                                                      meta.get("actions", []), meta.get("clarify"),
                                                                      winner_jobs=meta.get("winner_jobs", []),
                                                                      copy_jobs=meta.get("copy_jobs", []),
                                                                      user_id=w.user["tg_id"])),
                        "error": bool(meta.get("error")), "job_id": meta.get("job_id")})
        else:
            out.append({"role": "user", "text": m["content"]})
    return {"id": cid, "title": c["title"], "messages": out,
            "pending": {"job_id": pend[0]["id"], "progress": pend[0]["progress"]} if pend else None}


# ---------------------------------------------------------------- actions

@router.get("/actions")
async def list_actions(w: Who = Depends(who)):
    rows = actions.recent(w.scope, 60)
    out = []
    for a in rows:
        if not await actions.receipt_visible(a, w.user["tg_id"]):
            continue
        d = await actions.describe(a)
        d["created_by_name"] = access.display_name(access.get_user(a["created_by"])) if a["created_by"] else "KT Pilot"
        d["applied_by_name"] = access.display_name(access.get_user(a["applied_by"])) if a.get("applied_by") else ""
        d["can_confirm"] = actions.check_can_confirm(a, w.user["tg_id"]) is None
        d["can_approve"] = w.scope.can_approve and w.scope.allows_group(a.get("group_id"))
        out.append(d)
    return {"actions": out, "write_enabled": db.setting_bool("write_enabled")}


@router.get("/actions/{aid}/rollback-receipt")
async def rollback_receipt(aid: str, w: Who = Depends(who)):
    try:
        receipt = await actions.rollback_receipt(aid, w.user["tg_id"])
    except actions.ActionError as error:
        raise HTTPException(403, str(error)) from None
    return await actions.describe(receipt)


@router.post("/actions/{aid}/{op}")
async def action_op(aid: str, op: str, w: Who = Depends(who)):
    uid = w.user["tg_id"]
    a = actions.get(aid)
    if not a:
        raise HTTPException(404, "Изменение не найдено")
    try:
        if op == "apply":
            res = await actions.apply(aid, uid)
        elif op == "approve":
            if not (w.scope.can_approve and w.scope.allows_group(a.get("group_id"))):
                raise HTTPException(403, "Одобрить может тимлид или овнер")
            actions.mark(aid, "approved", uid)
            res = await actions.apply(aid, uid)
        elif op == "cancel":
            err = actions.check_can_confirm(a, uid)
            if err:
                raise HTTPException(403, err)
            res = await actions.cancel(aid, uid)
        elif op == "rollback":
            res = await actions.rollback(aid, uid)
        else:
            raise HTTPException(400, "Неизвестная операция")
    except actions.RollbackAccessDenied as e:
        raise HTTPException(403, str(e)) from None
    except actions.ActionError as e:
        raise HTTPException(400, str(e)) from None
    from . import bot
    if a.get("chat_id") and a.get("message_id"):
        try:
            await bot.render(int(a["chat_id"]), int(a["message_id"]))
        except telegram.TelegramError:
            pass
    if op in ("apply", "approve") and res and res.get("status") == "applied" and res.get("kind") == "offer_copy":
        # the question about a split goes to the conversation (visible in the app) and, for a bot chat, as buttons
        await bot.offer_copy_followup(res, int(res["created_by"] or uid), res.get("chat_id"),
                                      private=int(res.get("chat_id") or 0) != db.group_chat_id())
    return await actions.describe(res)


@router.post("/plan/offers")
async def plan_offers(body: dict, w: Who = Depends(who)):
    if not isinstance(body, dict) or "stream_id" not in body or isinstance(body.get("stream_id"), bool):
        raise HTTPException(400, "Укажите stream_id и список changes")
    changes = body.get("changes") or []
    if not isinstance(changes, list):
        raise HTTPException(400, "Поле changes должно быть списком")
    try:
        a = await actions.plan_stream_offers(w.scope, int(body["stream_id"]), changes,
                                             str(body.get("reason") or "Изменено вручную в приложении"))
    except actions.ActionError as e:
        raise HTTPException(400, str(e)) from None
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "Неверные параметры") from None
    return await actions.describe(a)


# ---------------------------------------------------------------- FB

@router.get("/fb/overview")
async def fb_overview(w: Who = Depends(who)):
    if not fbtool.enabled():
        return {"enabled": False}
    ov = fbtool.account_overview()
    if not w.scope.all:
        ov["accounts"] = [{"name": a["name"], "status_label": a["status_label"], "active": a["active"]}
                          for a in ov["accounts"]]
    return {"enabled": True, **ov}


@router.get("/fb/report")
async def fb_report(period: str = "7d", level: str = "campaign", search: str = "", only_active: bool = False,
                    w: Who = Depends(who)):
    if not fbtool.enabled():
        return {"enabled": False, "rows": []}
    return {"enabled": True, **await fbtool.report(w.scope, period, level, search, only_active, 200, provider="fbtool")}


@router.post("/fb/refresh")
async def fb_refresh(w: Who = Depends(who)):
    if not w.scope.can_approve:
        raise HTTPException(403, "Обновить FB вручную может тимлид или овнер")
    try:
        return await fbtool.refresh()
    except fbtool.FBToolError as e:
        raise HTTPException(400, str(e)) from None


@router.post("/fb/status/plan")
async def fb_status(body: dict, w: Who = Depends(who)):
    if not isinstance(body, dict) or not str(body.get("fb_id") or "").strip():
        raise HTTPException(400, "Укажите fb_id")
    level = str(body.get("level") or "ad")
    if level not in ("ad", "adset", "campaign"):
        raise HTTPException(400, "Неизвестный уровень объекта Facebook")
    try:
        a = await actions.plan_fb_status(w.scope, level, str(body["fb_id"]),
                                         bool(body.get("run")), str(body.get("reason") or "Из приложения"),
                                         fbtool_source=True, source_profile=body.get("source_profile"),
                                         source_cabinet=body.get("source_cabinet"))
    except actions.ActionError as e:
        raise HTTPException(400, str(e)) from None
    return await actions.describe(a)


# ---------------------------------------------------------------- team and settings (owner)

@router.get("/team")
async def team(w: Who = Depends(who)):
    _owner(w)
    names = await keitaro.group_names()
    users = []
    for u in db.q("SELECT * FROM users ORDER BY role='pending' DESC, last_seen DESC"):
        users.append({"id": u["tg_id"], "name": access.display_name(u), "role": u["role"],
                      "role_label": access.ROLES.get(u["role"]), "groups": db.jload(u["groups"], []),
                      "last_seen": u["last_seen"], "spent_today": round(llm.spent_today(u["tg_id"]), 4),
                      "fixed_owner": u["tg_id"] in config.settings.owners})
    return {"users": users, "groups": [{"id": k, "name": v, "owner": k in access.owner_groups()}
                                       for k, v in names.items()],
            "roles": [{"key": k, "label": v} for k, v in access.ROLES.items()]}


@router.post("/team/{tg_id}")
async def set_team(tg_id: int, body: dict, w: Who = Depends(who)):
    _owner(w)
    try:
        u = access.set_role(tg_id, body.get("role") or "pending", body.get("groups") or [], w.user["tg_id"])
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    return {"id": u["tg_id"], "role": u["role"], "groups": u["groups"]}


@router.get("/invites")
async def list_invites(w: Who = Depends(who)):
    _owner(w)
    names = await keitaro.group_names()
    out = []
    for i in access.invites():
        used = access.get_user(i["used_by"]) if i["used_by"] else None
        out.append({"token": i["token"], "role": i["role"], "role_label": access.ROLES.get(i["role"]),
                    "groups": [names.get(g, str(g)) for g in i["groups"]], "label": i["label"],
                    "link": telegram.app_link(f"inv_{i['token']}"),
                    "used_by": access.display_name(used) if used else None, "created_at": i["created_at"]})
    return {"invites": out}


@router.post("/invites")
async def new_invite(body: dict, w: Who = Depends(who)):
    _owner(w)
    try:
        token = access.create_invite(body.get("role") or "buyer", body.get("groups") or [], w.user["tg_id"],
                                     str(body.get("label") or ""))
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    return {"token": token, "link": telegram.app_link(f"inv_{token}")}


@router.delete("/invites/{token}")
async def revoke_invite(token: str, w: Who = Depends(who)):
    _owner(w)
    db.exe("UPDATE invites SET revoked=1 WHERE token=?", (token,))
    return {"ok": True}


EDITABLE = {"write_enabled", "digest_enabled", "digest_hour", "alerts_enabled", "daily_budget_usd",
            "user_daily_budget_usd", "fbtool_enabled", "min_clicks", "owner_groups", "fb_digest_send_empty", "fb_digest_hours", *notifications.PREFERENCE_KEYS}


@router.get("/settings")
async def get_settings(w: Who = Depends(who)):
    _owner(w)
    return {"settings": {k: db.get_setting(k) for k in sorted(EDITABLE)},
            "spent_today": round(llm.spent_today(), 4), "fb_quota": fbtool.quota(),
            "model": config.settings.llm_model}


@router.post("/settings")
async def post_settings(body: dict, w: Who = Depends(who)):
    _owner(w)
    for k, v in body.items():
        if k in EDITABLE:
            db.set_setting(k, int(v) if isinstance(v, bool) else v)
    db.audit(w.user["tg_id"], "settings", {k: v for k, v in body.items() if k in EDITABLE})
    return await get_settings(w)
