"""Launching from the Mini App: each creative becomes its own 1-3-1 campaign, uploaded one after another.

FBTool's upload does not identify the created campaign. Each job reserves its own URL-tag token; an upload is
linked only to the unique live campaign whose ads carry that token. Uploads run one at a time in a background
batch watched by the Mini App; the team hears about the result in Telegram.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import secrets
import re
from datetime import timedelta
from urllib.parse import parse_qs, quote, unquote_plus, urlsplit, urlunsplit

from . import access, autopilot, bridge, cabinets, db, keitaro, writes, launcher, rule_presets
from .telegram import esc

MAX_CAMPAIGNS = 12           # limit per worker chunk, not per approved plan
MAX_PLAN_CAMPAIGNS = 60
POLL_SECONDS = 15
UPLOAD_TIMEOUT_MIN = 30      # FBTool queues uploads: the sixth in a row waited over 15 minutes on 2026-10-09
READ_SECONDS = 45
STAGE_TEXT = {"queued": "в очереди", "submitted": "отправляется в FBTool", "creating": "FBTool создаёт кампанию",
              "found": "кампания найдена", "attached": "кампания привязана", "failed": "ошибка",
              "cancelled": "отменено", "requires_verification": "требует проверки"}
OPEN = ("queued", "submitted", "creating", "found")
LEGACY_STATUS = {"submitted": "uploading", "found": "creating", "attached": "done", "cancelled": "interrupted"}
_running: set[str] = set()
_tasks: set[asyncio.Task] = set()


class LaunchError(Exception):
    pass


def launch_marker(spec: dict) -> str:
    values = parse_qs(str(spec.get("url_tags") or "")).get("ktl", [])
    for key in ("link", "creative_link_url", "url"):
        if spec.get(key):
            values += parse_qs(urlsplit(str(spec[key])).query).get("ktl", [])
    unique = set(values)
    return next(iter(unique)) if len(unique) == 1 and all(re.fullmatch(r"[0-9a-f]{12}", v) for v in values) else ""


def correlated_spec(spec: dict) -> dict:
    """Reserve a per-upload token in Meta's short URL tags, after the mandatory ad/pixel parameters."""
    marker = launch_marker(spec) or secrets.token_hex(6)
    parts = [p for p in str(spec.get("url_tags") or "").lstrip("?").split("&") if p and p.split("=", 1)[0] != "ktl"]
    required = [p for p in parts if p.split("=", 1)[0] in ("ad", "pxl")]
    optional = [p for p in parts if p not in required]
    kept = required + [f"ktl={marker}"]
    if launcher._expanded_size("&".join(kept)) > launcher.URL_TAGS_BUDGET:
        raise LaunchError("Обязательные URL-параметры запуска не помещаются в лимит Facebook")
    for part in optional:
        if launcher._expanded_size("&".join(kept + [part])) <= launcher.URL_TAGS_BUDGET:
            kept.append(part)
    result = {**spec, "url_tags": "&".join(kept)}
    if spec.get("link"):
        # Correlation belongs to URL parameters, not the public destination. Legacy
        # links are normalized; canonical ad-info is the fallback when cached rows omit tags.
        link = urlsplit(str(spec["link"]))
        query = [p for p in link.query.split("&") if p and unquote_plus(p.split("=", 1)[0]) != "ktl"]
        result["link"] = urlunsplit((link.scheme, link.netloc, link.path, "&".join(query), link.fragment))
    return result


def creative_filename(name: str) -> str:
    """Keep the uploaded file's basename, including its extension, without exposing a local path."""
    return str(name or "").replace("\\", "/").rsplit("/", 1)[-1]


def creative_spec(spec: dict, name: str, parameter: str = "creative_id") -> dict:
    """Bind the known filename literally; Meta ad names need not identify the uploaded file."""
    filename = creative_filename(name)
    if not filename or filename in {".", ".."} or any(ord(c) < 32 or ord(c) == 127 for c in filename):
        raise LaunchError("У креатива нет корректного имени файла")
    parameter = parameter or "creative_id"
    if parameter in {"ad", "pxl", "ktl", "external_id", "ad_campaign_id"}:
        raise LaunchError("Параметр Creative ID совпадает с идентификатором атрибуции - проверьте параметры кампании")
    parts = [p for p in str(spec.get("url_tags") or "").lstrip("?").split("&")
             if p and unquote_plus(p.split("=", 1)[0]) != parameter]
    required = [p for p in parts if p.split("=", 1)[0] in ("ad", "pxl")]
    parts = required + [quote(parameter, safe="") + "=" + quote(filename, safe="")] + [p for p in parts if p not in required]
    result = correlated_spec({**spec, "url_tags": "&".join(parts)})
    # A long filename must never silently evict placements, names or another tracker field.
    without_marker = lambda values: sorted(p for p in values if p.split("=", 1)[0] != "ktl")
    if without_marker(result["url_tags"].split("&")) != without_marker(parts):
        raise LaunchError("Имя креатива слишком длинное для полной ссылки трекера - сократите имя файла")
    return result


def creative_names_by_campaign() -> dict[str, str]:
    """Recover original filenames only from completed uploads with an exact campaign association."""
    rows = db.q("""SELECT json_extract(j.value,'$.creative') AS name,
                         json_extract(j.value,'$.campaign_ids') AS campaigns
                    FROM fb_batches b, json_each(CASE WHEN json_valid(b.jobs) THEN b.jobs ELSE '[]' END) j
                   WHERE j.type='object' AND json_extract(j.value,'$.status')='done'
                     AND json_type(j.value,'$.creative')='text'""")
    names: dict[str, set[str]] = {}
    for row in rows:
        name = creative_filename(row["name"])
        if not name:
            continue
        for cid in db.jload(row["campaigns"], []):
            names.setdefault(str(cid), set()).add(name)
    return {cid: next(iter(values)) for cid, values in names.items() if len(values) == 1}


async def correlated_campaigns(account: str, ad: str, spec: dict, before: set[str], live: dict) -> tuple[list[str], str]:
    """Only a unique campaign carrying this upload's exact token belongs to this launcher."""
    marker = launch_marker(spec)
    if not marker:
        return [], "Нет метки залива. Проверьте кампанию в FBTool"
    known = {r["campaign_id"] for r in db.q("SELECT campaign_id FROM fb_campaigns")}
    stats = await bridge.stats(account)
    matching: set[str] = set()
    canonical_markers: dict[str, str] = {}
    for row in stats.get("rows", []):
        cid = str(row.get("campaign_id") or "")
        if (str(row.get("ad_account_id") or "").removeprefix("act_") != str(ad).removeprefix("act_")
                or not cid or cid in before or cid in known or cid not in live
                or str((live[cid] or {}).get("status") or "").upper() in ("DELETED", "ARCHIVED")):
            continue
        observed = launch_marker({"url_tags": row.get("url_tags"),
                                  "creative_link_url": row.get("creative_link_url")})
        ad_id = str(row.get("id") or "")
        if observed != marker and ad_id:
            # Cached statistics can omit or hold stale tags/links.
            # Read the actual ad before assigning ownership, once per ad in this pass.
            if ad_id not in canonical_markers:
                try:
                    info = await bridge.ad_info(account, ad_id)
                except bridge.BridgeError:
                    canonical_markers[ad_id] = ""
                else:
                    canonical_markers[ad_id] = launch_marker({"url_tags": info.get("url_tags"), "link": info.get("link")})
            observed = canonical_markers[ad_id]
        if observed == marker:
            matching.add(cid)
    if len(matching) > 1:
        return [], "Метка залива найдена у нескольких кампаний. Нужна ручная проверка"
    ids = list(matching)
    return ids, "Кампания с меткой залива пока не найдена. Проверьте результат в FBTool"


def pairs(ad_accounts: list[str], creatives: list[dict], mode: str = "each") -> list[tuple[str, dict]]:
    """Which creative goes to which ad account.

    «each» - every creative into every chosen ad account (one ad account and three creatives: three campaigns).
    «spread» - each ad account gets its own creative, round the list (three and three: three campaigns).
    """
    if not ad_accounts or not creatives:
        return []
    if mode == "spread":
        n = max(len(ad_accounts), len(creatives))
        return [(ad_accounts[i % len(ad_accounts)], creatives[i % len(creatives)]) for i in range(n)]
    return [(ad, c) for c in creatives for ad in ad_accounts]


def running_for(account: str) -> dict | None:
    row = db.one("SELECT id FROM fb_batches WHERE account=? AND status IN ('running','queued') "
                 "ORDER BY (status='running') DESC,created_at,chunk_index LIMIT 1", (str(account),))
    return get(row["id"]) if row else None


def job_key(plan_id: str, ad: str, creative_id: str, slot: int) -> str:
    return hashlib.sha256(db.jdump([plan_id, ad, creative_id, slot]).encode()).hexdigest()


def creative_id(path: str) -> str:
    return hashlib.sha256(path.encode()).hexdigest()


def start(account: str, keitaro_campaign_id: int, campaign_name: str, jobs: list[dict], user_id: int | None,
          parent_plan_id: str | None = None) -> dict:
    """Persist approved chunks together. Standalone starts remain limited to one worker chunk."""
    if not writes.allowed():
        raise LaunchError(writes.MESSAGE)
    if not jobs:
        raise LaunchError("Нечего запускать")
    limit = MAX_PLAN_CAMPAIGNS if parent_plan_id else MAX_CAMPAIGNS
    if len(jobs) > limit:
        raise LaunchError(f"За один раз можно создать не больше {limit} кампаний, а получилось {len(jobs)}")
    chunk_total = (len(jobs) + MAX_CAMPAIGNS - 1) // MAX_CAMPAIGNS
    first = secrets.token_hex(5)
    outer_transaction = db.conn().in_transaction
    with db.transaction():
        if running_for(account):
            raise LaunchError("В этом аккаунте уже идёт запуск. Дождитесь, пока он закончится")
        for index, offset in enumerate(range(0, len(jobs), MAX_CAMPAIGNS), 1):
            bid = first if index == 1 else secrets.token_hex(5)
            rows = []
            for slot, j in enumerate(jobs[offset:offset + MAX_CAMPAIGNS], offset + 1):
                creative = j["creative"]
                cid = creative.get("id") or creative_id(creative["path"])
                key = job_key(parent_plan_id or bid, j["ad_account"], cid, slot)
                rows.append({"n": slot, "ad_account": j["ad_account"], "creative": creative["name"],
                             "creative_id": cid, "path": creative["path"], "spec": j["spec"],
                             "pixel_pending": j.get("pixel_pending", False), "job_key": key,
                             "status": "queued", "stage_status": "queued",
                             **({"rule_version_id": j["rule_version_id"], "rule_policy": j.get("rule_policy")}
                                if "rule_version_id" in j else {})})
            now = autopilot._iso(autopilot._now_msk())
            db.exe("""INSERT INTO fb_batches(id,account,keitaro_campaign_id,campaign_name,jobs,status,created_by,
                      created_at,beat_at,parent_plan_id,chunk_index,chunk_total) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (bid, str(account), int(keitaro_campaign_id), campaign_name, db.jdump(rows),
                    "running" if index == 1 else "queued", user_id, now, now, parent_plan_id, index, chunk_total))
            _save_receipts(bid, rows)
    if not outer_transaction:
        dispatch(first)
    return public(get(first))


def dispatch(bid: str) -> None:
    if bid in _running:
        return
    _running.add(bid)
    t = asyncio.get_running_loop().create_task(_run(bid))
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


def get(bid: str) -> dict | None:
    """A batch as stored. Reading never changes it: any process may read (a script, a second worker), and only the
    process that runs a batch knows it is alive - on 2026-10-08 a diagnostic read from outside marked a running
    batch «прерван», and the Mini App stopped following it."""
    b = db.one("SELECT * FROM fb_batches WHERE id=?", (bid,))
    if not b:
        return None
    b["jobs"] = db.jload(b["jobs"], [])
    return b


STALE_SECONDS = 180
HEARTBEAT_SECONDS = 30


def _claim_next(account: str) -> str | None:
    with db.transaction() as c:
        row = running_for(account)
        if not row or row["status"] != "queued":
            return None
        c.execute("UPDATE fb_batches SET status='running',beat_at=? WHERE id=?",
                  (autopilot._iso(autopilot._now_msk()), row["id"]))
        return row["id"]


def resume_stale() -> list[str]:
    """Recover either a stale running chunk or a plan interrupted between chunks."""
    if not writes.allowed():
        return []
    resumed = []
    cutoff = autopilot._now_msk() - timedelta(seconds=STALE_SECONDS)
    for row in db.q("SELECT id, beat_at, created_at FROM fb_batches WHERE status='running'"):
        if row["id"] in _running:
            continue
        beat = autopilot._parse(row["beat_at"] or row["created_at"])
        if beat and beat > cutoff:
            continue
        with db.transaction() as c:
            claimed = c.execute("UPDATE fb_batches SET beat_at=? WHERE id=? AND status='running' AND beat_at IS ?",
                                (autopilot._iso(autopilot._now_msk()), row["id"], row["beat_at"])).rowcount
        if claimed:
            dispatch(row["id"])
            resumed.append(row["id"])
    for row in db.q("SELECT DISTINCT account FROM fb_batches WHERE status='queued'"):
        if (bid := _claim_next(row["account"])) is not None:
            dispatch(bid)
            resumed.append(bid)
    return resumed


def recent(limit: int = 5, user_id: int | None = None) -> list[dict]:
    where, args = ("WHERE created_by=?", (user_id,)) if user_id is not None else ("", ())
    return [public(get(r["id"])) for r in db.q(f"SELECT id FROM fb_batches {where} "
                                                "ORDER BY created_at DESC,chunk_index DESC,rowid DESC LIMIT ?",
                                                (*args, limit))]


def _stage(job: dict) -> str:
    if job.get("stage_status"):
        return job["stage_status"]
    if job["status"] == "done":
        if job.get("campaign_ids"):
            return "attached"
        return "cancelled" if "сухой режим" in job.get("note", "") else "requires_verification"
    return {"uploading": "submitted", "interrupted": "cancelled"}.get(job["status"], job["status"])


def counts(jobs: list[dict]) -> dict[str, int]:
    result = dict.fromkeys(STAGE_TEXT, 0)
    for j in jobs:
        stage = _stage(j)
        result[stage] = result.get(stage, 0) + 1
    return result


def _public_job(job: dict) -> dict:
    stage = _stage(job)
    result = {k: v for k, v in job.items() if k not in ("spec", "path", "pixel_pending", "halt_profile", "before")}
    result.update({k: job.get(k) for k in ("job_key", "verification_reason", "submitted_at", "reconciled_at")})
    result.update(stage_status=stage, status_text=STAGE_TEXT.get(stage, stage))
    if job["status"] == "done" and stage != "attached":
        result.update(status=LEGACY_STATUS.get(stage, stage), verification_reason=job.get("note"))
    return result


def public(b: dict | None) -> dict | None:
    if not b:
        return None
    jobs = [_public_job(j) for j in b["jobs"]]
    stage_counts = counts(jobs)
    beat = autopilot._parse(b.get("beat_at") or b.get("created_at"))
    quiet = int((autopilot._now_msk() - beat).total_seconds()) if beat else None
    status = b["status"]
    if status in ("done", "partial") and stage_counts["requires_verification"]:
        status = "requires_verification"
    return {**b, "status": status, "jobs": jobs, "done": stage_counts["attached"],
            "total": len(jobs), "quiet_seconds": quiet, "stage_counts": stage_counts,
            "requires_verification": stage_counts["requires_verification"],
            "failed": stage_counts["failed"] + stage_counts["cancelled"]}


def plan_progress(saved: dict, plan: dict) -> dict:
    chunks = [public(get(r["id"])) for r in db.q("SELECT id FROM fb_batches WHERE parent_plan_id=? ORDER BY chunk_index",
                                                 (saved["id"],))]
    if not chunks and saved.get("batch_id"):
        if (legacy := public(get(saved["batch_id"]))) is not None:
            chunks = [legacy]
    state = saved["status"]
    stage_counts = counts([j for c in chunks for j in c.get("jobs", [])])
    if chunks and all("status" in c for c in chunks):
        state = _summary_status(stage_counts, sum(c["total"] for c in chunks))
    return {"plan_id": saved["id"], "status": state, "expires_at": saved["expires_at"],
            "batch": chunks[0] if chunks else None, "chunks": chunks, "chunk_size": MAX_CAMPAIGNS,
            "chunk_count": plan.get("chunk_count", len(chunks) or int(bool(plan.get("pairs")))),
            "total_campaigns": plan.get("total_campaigns", len(plan.get("pairs", []))),
            "stage_counts": stage_counts, "requires_verification": stage_counts["requires_verification"]}


def _summary_status(stage_counts: dict, total: int) -> str:
    if stage_counts["queued"] == total:
        return "queued"
    if any(stage_counts[s] for s in OPEN):
        return "running"
    if stage_counts["attached"] == total:
        return "done"
    if stage_counts["requires_verification"]:
        return "requires_verification"
    if stage_counts["attached"]:
        return "partial"
    if stage_counts["cancelled"] == total:
        return "cancelled"
    return "failed"


def _save_receipts(bid: str, jobs: list[dict]) -> None:
    for j in jobs:
        if key := j.get("job_key"):
            db.exe("""INSERT INTO fb_launch_jobs(job_key,batch_id,slot_index,stage_status,verification_reason,
                      submitted_at,reconciled_at,upload_id) VALUES (?,?,?,?,?,?,?,?)
                      ON CONFLICT(job_key) DO UPDATE SET stage_status=excluded.stage_status,
                      verification_reason=excluded.verification_reason,submitted_at=excluded.submitted_at,
                      reconciled_at=excluded.reconciled_at,upload_id=excluded.upload_id""",
                   (key, bid, j["n"], _stage(j), j.get("verification_reason"), j.get("submitted_at"),
                    j.get("reconciled_at"), j.get("upload_id")))


def _save(b: dict) -> None:
    with db.transaction():
        db.exe("UPDATE fb_batches SET jobs=?, status=?, finished_at=?, beat_at=? WHERE id=?",
               (db.jdump(b["jobs"]), b["status"], b.get("finished_at"), autopilot._iso(autopilot._now_msk()), b["id"]))
        _save_receipts(b["id"], b["jobs"])


async def _run(bid: str) -> None:
    while bid:
        async def heartbeat(batch_id: str) -> None:
            while True:
                await asyncio.sleep(HEARTBEAT_SECONDS)
                db.exe("UPDATE fb_batches SET beat_at=? WHERE id=? AND status='running'",
                       (autopilot._iso(autopilot._now_msk()), batch_id))

        beat = asyncio.create_task(heartbeat(bid))
        try:
            account = await _run_chunk(bid)
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
            _running.discard(bid)
        if not account or not writes.allowed() or not (bid := _claim_next(account)):
            return
        _running.add(bid)


def _set_stage(job: dict, stage: str, **values) -> None:
    job.update(stage_status=stage, status=LEGACY_STATUS.get(stage, stage), **values)


def _verify(job: dict, reason: str, *, halt: bool = False) -> None:
    _set_stage(job, "requires_verification", verification_reason=reason, error=reason, halt_profile=halt)


def _blocked_reason(b: dict) -> str:
    previous = []
    if b.get("parent_plan_id") and b["chunk_index"] > 1:
        previous = [j for row in db.q("SELECT jobs FROM fb_batches WHERE parent_plan_id=? AND chunk_index<?",
                                      (b["parent_plan_id"], b["chunk_index"])) for j in db.jload(row["jobs"], [])]
    for job in [*previous, *b["jobs"]]:
        if job.get("halt_profile") or job.get("error_code") == "meta_auth_required":
            return job.get("verification_reason") or job.get("error") or "Проверьте профиль FBTool"
    return ""


async def _run_chunk(bid: str) -> str | None:
    try:
        b = get(bid)
        if not b or b["status"] != "running":
            return None
        if len(b["jobs"]) > MAX_CAMPAIGNS:
            raise LaunchError("Превышен лимит порции запуска")
        blocked = _blocked_reason(b)
        for job in b["jobs"]:
            stage = _stage(job)
            if stage == "queued":
                if blocked:
                    _set_stage(job, "cancelled", error=f"Запуск не отправлен. {blocked}")
                    _save(b)
                    continue
                if not writes.allowed():
                    job["note"] = writes.MESSAGE + ": запуск остаётся в очереди"
                    _save(b)
                    return None
                await _one(b, job)
                if _stage(job) == "queued":
                    _save(b)
                    return None
            elif stage in ("submitted", "creating", "found"):
                if job.get("upload_id"):
                    await _follow(b, job)
                else:
                    await _reconcile_unknown(b, job)
            else:
                continue
            if job.get("halt_profile") or job.get("error_code") == "meta_auth_required":
                blocked = _blocked_reason(b)
            _save(b)
        b["status"] = _summary_status(counts(b["jobs"]), len(b["jobs"])) if b["jobs"] else "failed"
        b["finished_at"] = autopilot._iso(autopilot._now_msk())
        _save(b)
        try:
            async with asyncio.timeout(READ_SECONDS):
                await _report(b)
        except Exception as e:
            db.audit(None, "fb_batch_report_error", {"batch": bid, "error": repr(e)[:300]})
        return b["account"]
    except writes.WriteDisabled:
        b = get(bid)
        if b:
            _save(b)
    except Exception as e:  # noqa: BLE001 - a batch never dies silently
        db.audit(None, "fb_batch_error", {"batch": bid, "error": repr(e)[:400]})
        b = get(bid) or {}
        if b:
            for j in b["jobs"]:
                if _stage(j) == "queued":
                    _set_stage(j, "cancelled", error="Запуск не отправлен из-за внутренней ошибки")
                elif _stage(j) in OPEN:
                    _verify(j, "Результат отправки не подтверждён из-за внутренней ошибки", halt=True)
            b.update(status=_summary_status(counts(b["jobs"]), len(b["jobs"])) if b["jobs"] else "failed",
                     finished_at=autopilot._iso(autopilot._now_msk()))
            _save(b)
            return b["account"]
    return None


async def _one(b: dict, job: dict) -> None:
    account, ad = b["account"], job["ad_account"]
    job["spec"] = correlated_spec(job["spec"])
    try:
        async with asyncio.timeout(READ_SECONDS):
            live = await bridge.live(account, ad)
            if not isinstance(live.get("campaigns"), dict):
                raise bridge.BridgeError("FBTool не предоставил список кампаний кабинета")
            before = sorted(live["campaigns"])
            await _authorize_upload(b, job)
        if job.get("pixel_pending"):
            result = await bridge.ensure_pixel(account, ad, f"tg:{b['created_by']}")
            pixel = str(result.get("pixel") or "")
            if not pixel.isdigit() and result.get("dry_run") is not True:
                raise bridge.UncertainLaunch("FBTool не подтвердил пиксель кабинета")
            if pixel:
                tags = job["spec"]["url_tags"]
                tags = "&".join(part.rsplit("=", 1)[0] + "=" + pixel if part.endswith("=" + launcher.PIXEL_MACRO)
                                else part for part in tags.split("&"))
                if launcher._expanded_size(tags) > launcher.URL_TAGS_BUDGET:
                    raise LaunchError("С пикселем параметры ссылки превышают лимит Facebook")
                job["spec"].update(pixel=pixel, url_tags=tags)
            else:
                # A dry-run pixel response must not authorize a live upload without an actual pixel.
                _set_stage(job, "cancelled", note="Сухой режим: пиксель и кампания не созданы")
                return
            async with asyncio.timeout(READ_SECONDS):
                await _authorize_upload(b, job)
    except (writes.WriteDisabled, bridge.WriteBlocked):
        job["note"] = writes.MESSAGE + ": запуск остаётся в очереди"
        return
    except bridge.NeedSession as e:
        _verify(job, _upload_text(e) or "Сессия FBTool истекла", halt=True)
        return
    except bridge.UncertainLaunch as e:
        _verify(job, _upload_text(e), halt=True)
        return
    except TimeoutError:
        _verify(job, "Истекло время проверки данных перед отправкой")
        return
    except (LaunchError, bridge.BridgeError, keitaro.KeitaroError) as e:
        _set_stage(job, "cancelled", error=f"Запуск отменён перед отправкой: {_upload_text(e)}")
        return

    now = autopilot._iso(autopilot._now_msk())
    # Persist the send intent and marker before the only non-idempotent campaign request.
    _set_stage(job, "submitted", started_at=now, submitted_at=now, before=before)
    _save(b)
    try:
        res = await bridge.launch({**job["spec"], "creatives": [job["path"]], "caller": f"tg:{b['created_by']}"})
    except (writes.WriteDisabled, bridge.WriteBlocked):
        _set_stage(job, "queued", note=writes.MESSAGE + ": запуск остаётся в очереди", submitted_at=None)
        return
    except bridge.NeedSession as e:
        await _reconcile_unknown(b, job, _upload_text(e) or "Сессия FBTool истекла", halt=True)
        return
    except (bridge.UncertainLaunch, TimeoutError) as e:
        await _reconcile_unknown(b, job, _upload_text(e) or "Истекло время ожидания ответа FBTool")
        return
    except bridge.BridgeError as e:
        _set_stage(job, "failed", error=_upload_text(e))
        return
    if res.get("dry_run") is True:
        _set_stage(job, "cancelled", note="Сухой режим: форма заполнена, залив не создан")
        return
    uid = str(res.get("upload_id") or "")
    if not uid.isdigit() or db.one("SELECT job_key FROM fb_launch_jobs WHERE upload_id=? AND job_key<>?",
                                   (uid, job.get("job_key") or "")):
        await _reconcile_unknown(b, job, "FBTool не вернул однозначный номер залива")
        return
    _set_stage(job, "creating", upload_id=uid, receipt_at=autopilot._iso(autopilot._now_msk()))
    _save(b)
    await _follow(b, job)


async def _authorize_upload(b: dict, job: dict) -> None:
    """Queued jobs carry no lasting permission: refresh it after preflight, at each upload boundary."""
    user_id = int(b.get("created_by") or 0)
    scope = access.scope_for(user_id)
    if not scope.can_write:
        raise LaunchError("У автора запуска больше нет права запускать рекламу")
    campaign = None
    if not scope.all or job.get('rule_version_id') is not None:
        campaign = await keitaro.campaign(int(b["keitaro_campaign_id"]))
    from fastapi import HTTPException
    from . import launch_api
    try:
        await launch_api.require_preset(str((job.get("spec") or {}).get("preset") or ""),
                                        campaign or {"name": b.get("campaign_name") or ""})
    except HTTPException as e:
        if isinstance(e.__context__, bridge.NeedSession):
            raise e.__context__ from None
        raise LaunchError(str(e.detail)) from None
    # Role and cabinet ownership can change while the campaign request is in flight.
    writes.require_enabled()
    scope = access.scope_for(user_id)
    if not scope.can_write:
        raise LaunchError("У автора запуска больше нет права запускать рекламу")
    if not scope.all and (not campaign or not scope.allows_group(campaign.get("group_id"))):
        raise LaunchError("Кампания Keitaro больше не доступна автору запуска в его группе")
    why = cabinets.may_launch(scope, b["account"], job["ad_account"])
    if why:
        raise LaunchError(why)
    if job.get('rule_version_id') is not None:
        try:
            rule_presets.validate_launch(user_id, job['rule_version_id'], campaign, b['account'], job['ad_account'],
                                          accepted=True, pinned=job.get('rule_policy'))
        except rule_presets.PolicyError as e:
            raise LaunchError(str(e)) from None
    # Callers must not await again before starting the write this check authorizes.


def _upload_text(value) -> str:
    """External diagnostics can contain Graph URLs/tokens; buyers need the reason only."""
    text = str(value or "")
    # Redact complete headers before joining lines: cookies can contain several values,
    # and Authorization includes an authentication scheme as well as its credential.
    text = re.sub(r'''(?im)\b(authorization|set-cookie|cookie)["']?\s*[:=]\s*(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\r\n]*)''',
                  lambda match: match.group(1) + ': [скрыто]', text)
    text = re.sub(r'https?://[^\s<>"\']+', "[ссылка скрыта]", text)
    text = re.sub(r'(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+', "Bearer [скрыто]", text)
    text = re.sub(r'(?i)\b(access_token|authorization|cookie|password|token)(["\s:=]+)[^\s,;]+',
                  r'\1\2[скрыто]', text)
    return " ".join(text.split())[:600]


def _upload_failure(task: dict) -> tuple[str, str, str]:
    logs = task.get("log") or []
    failed_log = next((entry for entry in reversed(logs) if entry.get("failed")), {})
    reason = _upload_text(task.get("error") or failed_log.get("error"))
    status = _upload_text(task.get("status"))
    last_step = _upload_text(failed_log.get("text") or (logs[-1].get("text") if logs else ""))
    detail = reason or (status if status.lower() not in ("ошибка", "error", "failed") else "") or last_step
    if ("authenticate your account in ads manager" in detail.lower()
            or "requires the user to take a pending action" in detail.lower()):
        return ("meta_auth_required",
                "Meta требует подтвердить вход в Ads Manager. Откройте профиль Facebook этого аккаунта "
                "и завершите проверку безопасности. Проверьте уже созданные кампании перед повтором.", detail)
    if reason or (status and status.lower() not in ("ошибка", "error", "failed")):
        return "upload_failed", detail, detail
    return ("upload_failed", "FBTool: ошибка" + (" на шаге «" + last_step + "»" if last_step else "")
            + ". Сервис не сообщил подробную причину.", detail)


async def _follow(b: dict, job: dict) -> None:
    ad = job["ad_account"]
    before = set(job["before"]) if "before" in job else None
    lid = job.get("launch_id")
    if not job.get("job_key"):
        ln = db.one("SELECT * FROM fb_launches WHERE upload_id=? ORDER BY id DESC LIMIT 1", (job["upload_id"],)) or {}
        if before is None and ln:
            snapshot = db.jload(ln.get("campaigns_before"), {})
            if ad in snapshot:
                before = set(snapshot[ad])
        lid = lid or ln.get("id")
        if ln.get("resolved_at") and db.jload(ln.get("campaigns"), []):
            _set_stage(job, "attached", campaign_ids=db.jload(ln["campaigns"], []))
            return

    receipt_at = autopilot._parse(job.get("receipt_at")) or autopilot._now_msk()
    elapsed = max(0, (autopilot._now_msk() - receipt_at).total_seconds())
    finished = False
    try:
        async with asyncio.timeout(max(0, UPLOAD_TIMEOUT_MIN * 60 - elapsed)):
            while True:
                await asyncio.sleep(POLL_SECONDS)
                try:
                    async with asyncio.timeout(READ_SECONDS):
                        info = await bridge.upload_info(job["upload_id"])
                except bridge.NeedSession:
                    raise
                except (bridge.BridgeError, TimeoutError):
                    continue
                if not isinstance(info, dict) or (info.get("id") and str(info["id"]) != job["upload_id"]):
                    _verify(job, "FBTool не подтвердил номер залива", halt=True)
                    return
                tasks = info.get("tasks") or [{}]
                task = next((t for t in tasks if t.get("failed")), tasks[0]) if info.get("failed") else tasks[0]
                if task.get("log"):
                    job["log"] = _upload_text(task["log"][-1].get("text"))
                    _save(b)
                if info.get("failed"):
                    code, message, detail = _upload_failure(task)
                    job.update(error_code=code, upload_error=detail)
                    if code == "meta_auth_required" or re.search(r"timeout|timed out|session expir|сесси.*истек|не ответил вовремя",
                                                                  detail, re.I):
                        _verify(job, message, halt=True)
                    else:
                        _set_stage(job, "failed", error=message)
                    if lid:
                        db.exe("UPDATE fb_launches SET resolved_at=?, campaigns='[]' WHERE id=?",
                               (autopilot._iso(autopilot._now_msk()), lid))
                    return
                if info.get("finished") is True:
                    finished = True
                    if ("succeeded" in info and info["succeeded"] != 1) or ("total" in info and info["total"] != 1):
                        _verify(job, "FBTool не подтвердил успешное завершение одной кампании")
                        return
                    await _reconcile_finished(b, job, lid, before)
                    return
    except bridge.NeedSession as e:
        _verify(job, _upload_text(e) or "Сессия FBTool истекла", halt=True)
    except TimeoutError:
        _verify(job, "Истекло время проверки кампании в FBTool", halt=not finished)


async def _lookup(b: dict, job: dict, before: set[str]) -> tuple[list[str], str, dict]:
    async with asyncio.timeout(READ_SECONDS):
        data = await bridge.live(b["account"], job["ad_account"])
        live = data.get("campaigns") or {}
        ids, note = await correlated_campaigns(b["account"], job["ad_account"], job["spec"], before, live)
        return ids, note, live


async def _reconcile_finished(b: dict, job: dict, lid: int | None, before: set[str] | None) -> None:
    if before is None:
        _verify(job, "Нет снимка кабинета до отправки. Проверьте кампанию в FBTool")
        return
    for attempt in range(3):
        if attempt:
            await asyncio.sleep(POLL_SECONDS * attempt)
        try:
            ids, note, live = await _lookup(b, job, before)
        except bridge.NeedSession:
            raise
        except (bridge.BridgeError, TimeoutError):
            ids, note = [], "Данные Facebook недоступны. Проверьте кампанию в FBTool"
        job["reconciled_at"] = autopilot._iso(autopilot._now_msk())
        if ids:
            _set_stage(job, "found", campaign_ids=ids)
            _save(b)
            try:
                async with asyncio.timeout(READ_SECONDS):
                    await _authorize_upload(b, job)
            except (LaunchError, writes.WriteDisabled, keitaro.KeitaroError, bridge.BridgeError, TimeoutError) as e:
                job["policy_attach_error"] = _upload_text(e) or "Проверка прав не завершилась"
            with db.transaction():
                if not lid:
                    lid = autopilot.record_launch(job["upload_id"], b["account"], [job["ad_account"]],
                                                  int(b["keitaro_campaign_id"]), {job["ad_account"]: sorted(before)},
                                                  b["created_by"], False)
                job["launch_id"] = lid
                _take(b, job, lid, ids, live)
                _save(b)
            return
    _verify(job, note)


async def _reconcile_unknown(b: dict, job: dict, reason: str = "FBTool не подтвердил отправку до перезапуска",
                             *, halt: bool = False) -> None:
    ids = []
    if "before" in job and launch_marker(job.get("spec") or {}):
        try:
            ids, _, _ = await _lookup(b, job, set(job["before"]))
        except (bridge.BridgeError, TimeoutError):
            pass
        job["reconciled_at"] = autopilot._iso(autopilot._now_msk())
    if ids:
        job["campaign_ids"] = ids
        reason += ". Кампания с меткой найдена, но FBTool не подтвердил завершение залива"
    # No result from statistics is not proof that the write never happened.
    _verify(job, reason + ". Повтор не отправлен, чтобы не задвоить кампанию", halt=halt or (not ids and bool(job.get("job_key"))))
    if not job.get("job_key"):
        job["status"] = "failed"


def _take(b: dict, job: dict, lid: int, new: list[str], live: dict) -> None:
    """The campaigns this upload made go to the autopilot, named after the creative so the team can tell them apart."""
    stem = os.path.splitext(job["creative"])[0]
    now = autopilot._iso(autopilot._now_msk())
    for cid in new:
        name = f"{(live.get(cid) or {}).get('name') or 'FB'} · {stem}"
        autopilot.manage(cid, b["account"], job["ad_account"], name, int(b["keitaro_campaign_id"]), b["created_by"],
                         lid, managed=not job.get('policy_attach_error') and
                         not ('rule_version_id' in job and job['rule_version_id'] is None))
        if job.get('rule_version_id') is not None and not job.get('policy_attach_error'):
            try:
                rule_presets.attach_launch_policy(int(b.get('created_by') or 0), cid, job.get('rule_policy') or {})
            except rule_presets.PolicyError as e:
                db.exe('UPDATE fb_campaigns SET managed=0,stopped_reason=? WHERE campaign_id=?', (str(e), cid))
                job['policy_attach_error'] = str(e)
        current = db.one('SELECT managed FROM fb_campaigns WHERE campaign_id=?',(cid,)) or {}
        autopilot.journal("managed", campaign_id=cid, campaign_name=name, executed="кампания взята в управление" if current.get('managed') else "реклама создана без автопилота",
                          reason=f"запуск из мини-аппа, залив #{job['upload_id']}")
    db.exe("UPDATE fb_launches SET resolved_at=?, campaigns=? WHERE id=?", (now, db.jdump(new), lid))
    _set_stage(job, "attached", campaign_ids=new, verification_reason=None)
    if job.get('policy_attach_error'):
        job['note'] = 'Реклама создана; автопилот не включён: ' + job['policy_attach_error']


async def _report(b: dict, target: int | None = None) -> None:
    from . import bot, notifications
    if target is None:
        jobs = [{'account': b['account'], 'created_by': b.get('created_by'), **j} for j in b['jobs']]
        for uid, parts in notifications.partition(jobs=jobs).items():
            await _report({**b, 'jobs': parts['jobs']}, uid)
        return
    lines = [f"🚀 <b>Запуск рекламы</b> · {esc(b.get('campaign_name') or ('Keitaro #' + str(b['keitaro_campaign_id'])))}"]
    for j in b["jobs"]:
        if j["status"] == "done" and j.get("campaign_ids"):
            lines.append(f"✅ {esc(j['ad_account'])} · {esc(j['creative'])} → кампания {esc(', '.join(j['campaign_ids']))}"
                         + (" без автопилота" if j.get('policy_attach_error') or ('rule_version_id' in j and j['rule_version_id'] is None) else " на автопилоте"))
        else:
            detail = j.get("verification_reason") or j.get("error") or j.get("note") or STAGE_TEXT[_stage(j)]
            lines.append(f"⚠ {esc(j['ad_account'])} · {esc(j['creative'])}: {esc(detail)}")
    lines.append("Автопилот проверяет кампании каждые 30 минут и сам останавливает адсеты по правилам.")
    await notifications.send([target], "\n".join(lines), [[bot.open_button(True, "Открыть автопилот", "autopilot")]])
