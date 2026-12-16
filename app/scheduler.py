"""Background loop: morning digest, alerts, scheduled reports, FBTool sync."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone

from . import access, actions, analytics, bot, bridge, config, db, digest, fbtool, telegram, keitaro, notifications, providers
from . import semantics as sem
from .tg_format import details_block, esc, header, kv_block

SYSTEM = access.Scope(0, "owner")
ALERT_EVERY_MIN = 30
ALERT_COOLDOWN_H = 48
FB_ACCOUNTS_EVERY_H = 6
FB_STATS_EVERY_H = 3
MECH_EVERY_H = 6
DAILY_LIMIT_STALE_SECONDS = 86400
DAILY_LIMIT_RETRY_SECONDS = 900
DAILY_LIMIT_MANUAL_INTERVAL = 60


def _hours_since(ts: str) -> float:
    if not ts:
        return 1e9
    try:
        dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return 1e9
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600


async def loop() -> None:
    await asyncio.sleep(20)
    limits = None
    try:
        while True:
            try:
                await tick()
                if limits is None or limits.done():
                    limits = asyncio.create_task(_daily_limit_tick())
            except Exception as e:  # noqa: BLE001 - keep the loop alive
                db.audit(None, "scheduler_error", {"error": repr(e)[:500]})
            await asyncio.sleep(60)
    finally:
        if limits is not None:
            limits.cancel()
            await asyncio.gather(limits, return_exceptions=True)


async def _daily_limit_tick() -> None:
    try:
        await sync_daily_limits()
    except Exception as error:
        db.audit(None, "fb_daily_limit_sync_error", {"error_type": type(error).__name__})


def daily_limit_epoch(value) -> float | None:
    try:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value)
            return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
        if not isinstance(value, bool) and (number := db.daily_limit_amount(value)) is not None:
            return datetime.fromtimestamp(float(number), timezone.utc).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return None


def daily_limit_is_stale(row: dict, now: float) -> bool:
    epoch = daily_limit_epoch(row.get("source_synced_at"))
    return bool(row.get("stale")) or epoch is None or now - epoch >= DAILY_LIMIT_STALE_SECONDS


def _daily_limit_targets() -> dict[str, set[str]]:
    by_profile: dict[str, set[str]] = {}
    for row in providers.fbtool_accounts(db.q("SELECT account, ad_account FROM fb_cabinets"), "account"):
        account, cabinet = row["account"] or "", row["ad_account"] or ""
        if account.isascii() and account.isdecimal() and cabinet.isascii() and cabinet.isdecimal():
            by_profile.setdefault(account, set()).add(cabinet)
    return by_profile


def _claim_limit_sync(profile: str, ads: set[str], manual: bool) -> str | None:
    interval = DAILY_LIMIT_MANUAL_INTERVAL if manual else DAILY_LIMIT_RETRY_SECONDS
    with db.transaction():
        now = time.time()
        attempted = db.one("SELECT attempted_at FROM fb_daily_limit_sync WHERE fb_profile=?", (profile,))
        if attempted and now - attempted["attempted_at"] < interval:
            return "Лимиты уже запрашивали недавно. Повторите чуть позже" if manual else ""
        if not manual:
            rows = {r["ad_account_id"]: r for r in db.q(
                "SELECT ad_account_id,source_synced_at,stale FROM fb_ad_account_limits WHERE fb_profile=?", (profile,))}
            if all(ad in rows and not daily_limit_is_stale(rows[ad], now) for ad in ads):
                return ""
        db.exe("INSERT INTO fb_daily_limit_sync(fb_profile,attempted_at) VALUES (?,?) "
               "ON CONFLICT(fb_profile) DO UPDATE SET attempted_at=excluded.attempted_at", (profile, now))
    return None


def _daily_limit_error(profile: str, ads: set[str], error: str) -> str:
    with db.transaction():
        for ad in ads:
            db.exe("""INSERT INTO fb_ad_account_limits(fb_profile,ad_account_id,dsl_status,stale,source_error,updated_at)
                      VALUES (?,?,'error',1,?,?) ON CONFLICT(fb_profile,ad_account_id) DO UPDATE SET
                      stale=1,source_error=excluded.source_error,updated_at=excluded.updated_at""",
                   (profile, ad, error, time.time()))
    return error


def _record_daily_limits(profile: str, ads: set[str], envelope: dict) -> str | None:
    if envelope.get("need_session"):
        return _daily_limit_error(profile, ads, "Обновите авторизацию в FBTool")
    if (envelope.get("error") or envelope.get("ok") is False or envelope.get("success") is False
            or envelope.get("status") in ("error", "failed")):
        return _daily_limit_error(profile, ads, "FBTool не обновил дневные лимиты")
    epoch = daily_limit_epoch(envelope.get("synced_at"))
    items = envelope.get("items")
    if (str(envelope.get("account")) != profile or epoch is None or epoch > time.time() + 300
            or not isinstance(items, list) or not isinstance(envelope.get("stale"), bool)):
        return _daily_limit_error(profile, ads, "FBTool вернул неполные данные о лимитах")
    synced_at = datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")
    matching = {}
    for row in items:
        if not isinstance(row, dict) or str(row.get("account_id")) != profile:
            continue
        ad = str(row.get("ad_account_id") or "").removeprefix("act_")
        if ad in ads:
            if ad in matching:
                return _daily_limit_error(profile, ads, "FBTool вернул повторяющиеся данные кабинетов")
            matching[ad] = row
    if not matching:
        return _daily_limit_error(profile, ads, "FBTool не вернул данные выбранных кабинетов")
    stale_snapshot = envelope["stale"] or time.time() - epoch >= DAILY_LIMIT_STALE_SECONDS
    stale_error = "FBTool вернул устаревшие данные о лимитах" if stale_snapshot else None
    with db.transaction():
        previous = {r["ad_account_id"]: daily_limit_epoch(r["source_synced_at"]) for r in db.q(
            "SELECT ad_account_id,source_synced_at FROM fb_ad_account_limits WHERE fb_profile=?", (profile,))}
        for ad in ads:
            last_epoch = previous.get(ad)
            if last_epoch is not None and (stale_snapshot or last_epoch > epoch):
                if stale_snapshot:
                    db.exe("UPDATE fb_ad_account_limits SET stale=1,source_error=?,updated_at=? "
                           "WHERE fb_profile=? AND ad_account_id=?", (stale_error, time.time(), profile, ad))
                continue
            row = matching.get(ad, {})
            upstream_status = str(row.get("dsl_status") or "").lower()
            limit = db.daily_limit_amount(row.get("daily_spend_limit"))
            if upstream_status in ("known", "ok") and limit is not None:
                status = "known"
            elif upstream_status in ("unlimited", "error"):
                status = upstream_status
            else:
                status = "unknown"
            remaining = db.daily_limit_amount(row.get("daily_spend_remaining"))
            cap = db.daily_limit_amount(row.get("spend_cap"))
            currency = row.get("currency")
            if not isinstance(currency, str) or len(currency) != 3 or not currency.isascii() or not currency.isalpha():
                currency = None
            db.exe("""INSERT INTO fb_ad_account_limits(fb_profile,ad_account_id,daily_spend_limit,
                      daily_spend_remaining,spend_cap,currency,dsl_status,source_synced_at,stale,source_error,updated_at)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(fb_profile,ad_account_id) DO UPDATE SET
                      daily_spend_limit=excluded.daily_spend_limit, daily_spend_remaining=excluded.daily_spend_remaining,
                      spend_cap=excluded.spend_cap, currency=excluded.currency, dsl_status=excluded.dsl_status,
                      source_synced_at=excluded.source_synced_at, stale=excluded.stale,
                      source_error=excluded.source_error, updated_at=excluded.updated_at""",
                   (profile, ad, format(limit, "f") if status == "known" else None,
                    format(remaining, "f") if remaining is not None else None,
                    format(cap, "f") if cap is not None else None, currency.upper() if currency else None,
                    status, synced_at, int(stale_snapshot or status == "error"),
                    "FBTool не определил лимит кабинета" if status == "error" else stale_error, time.time()))
    return stale_error


async def sync_daily_limits(targets: dict[str, set[str]] | None = None, *, manual: bool = False) -> dict[str, str]:
    if not manual and not db.setting_bool("fb_dsl_auto_sync"):
        return {}
    targets = _daily_limit_targets() if targets is None else targets
    if not bridge.enabled():
        return dict.fromkeys(targets, "FBTool-мост не подключён") if manual else {}
    errors = {}
    requested = 0
    for profile, ads in sorted(targets.items()):
        if not manual and not db.setting_bool("fb_dsl_auto_sync"):
            break
        if not ads:
            continue
        # The Web snapshot does not debit the Beta quota. Honor its reserve without editing its ledger.
        if fbtool.enabled() and not fbtool.can_spend(requested + 1, on_demand=manual):
            if manual:
                errors[profile] = "Дневная квота запросов FBTool исчерпана"
            continue
        skipped = _claim_limit_sync(profile, ads, manual)
        if skipped is not None:
            if skipped:
                errors[profile] = skipped
            continue
        requested += 1
        try:
            envelope = await bridge.get_ad_account_limits(profile, refresh=True)
        except bridge.NeedSession:
            envelope = {"need_session": True}
        except bridge.BridgeError:
            envelope = {"error": True}
        error = _record_daily_limits(profile, ads, envelope)
        if error:
            errors[profile] = error
    return errors


async def autopilot_loop() -> None:
    """Paid-traffic checks must not wait behind reports, synchronization or Telegram retries."""
    from . import autopilot, winner_launches, campaign_copies, bulka_delivery
    await asyncio.sleep(20)
    while True:
        try:
            bulka_delivery.wake()
        except Exception as error:
            db.audit(None,"bulka_delivery_recovery_error",{"error_type":type(error).__name__})
        try:
            campaign_copies.recover()
        except Exception as error:
            db.audit(None,'ai_copy_recovery_error',{'error_type':type(error).__name__})
        try:
            winner_launches.recover()
        except Exception as error:
            db.audit(None,'ai_winner_recovery_error',{'error_type':type(error).__name__})
        try:
            if autopilot.enabled():
                await autopilot.tick()
        except Exception as error:  # Cancellation propagates; ordinary failures retain the next check.
            db.audit(None, 'fb_background_error', {'error': repr(error)[:500]})
        await asyncio.sleep(60)


async def tick() -> None:
    now = datetime.now(sem.tz())
    today = str(now.date())
    if config.settings.bot_token and not (telegram.bot_username and bot.bot_id):
        await bot.ensure_identity()
    if db.get_setting('notification_cleanup_day') != today:
        notifications.prune_deliveries()
        db.set_setting('notification_cleanup_day', today)
    await morning_digest(now)
    # scheduled reports
    hhmm = f"{now:%H:%M}"
    for r in db.q("SELECT * FROM reports WHERE saved=1 AND schedule=? AND (last_sent IS NULL OR last_sent<>?)",
                  (hhmm, today)):
        db.exe("UPDATE reports SET last_sent=? WHERE id=?", (today, r["id"]))
        await send_scheduled(r)
    # alerts
    if notifications.category_enabled("notify_alerts") and (now.hour >= 8 or now.hour < 1) \
            and _hours_since(db.get_setting("last_alerts_at")) * 60 >= ALERT_EVERY_MIN:
        db.set_setting("last_alerts_at", db.now())
        if not (_al and not _al[0].done()):
            _al[:] = [asyncio.ensure_future(patient_alerts())]
    # FBTool
    if fbtool.enabled() or providers.bulka_enabled():
        if fbtool.enabled() and _hours_since(db.get_setting("fb_accounts_synced_at")) >= FB_ACCOUNTS_EVERY_H:
            try:
                await fbtool.sync_accounts()
            except fbtool.FBToolError as e:
                db.set_setting("fb_accounts_synced_at", db.now())
                db.audit(None, "fbtool_error", {"error": str(e)})
        stats_attempt = db.get_setting("fb_stats_attempted_at") or db.get_setting("fb_stats_synced_at")
        if now.hour >= 7 and _hours_since(stats_attempt) >= FB_STATS_EVERY_H:
            try:
                if fbtool.enabled():
                    await fbtool.sync_stats(days=2)
                else:
                    await fbtool.sync_stats(days=2, provider="bulka")
            except fbtool.FBToolError as e:
                db.audit(None, "fbtool_error", {"error": str(e)})
        await fb_account_alerts([])
        await fb_ad_alerts()
    # page mechanics of the busiest video offers, read ahead so a diagnosis does not wait for the model
    if _hours_since(db.get_setting("mechanics_warmed_at")) >= MECH_EVERY_H and not (_warm and not _warm[0].done()):
        db.set_setting("mechanics_warmed_at", db.now())
        _warm[:] = [asyncio.ensure_future(warm_mechanics())]
    # The autopilot has its own lifecycle task; slow reports cannot postpone traffic checks.
    from . import launches
    if bridge.enabled():
        try:
            launches.resume_stale()       # launch batches whose runner went away (a restart) carry on
        except Exception as e:  # noqa: BLE001
            db.audit(None, "fb_batch_resume_error", {"error": repr(e)[:300]})
    # expire stale drafts
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=actions.TTL_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    db.exe("UPDATE actions SET status='expired', updated_at=? WHERE status IN ('pending','needs_approval') "
           "AND created_at < ?", (db.now(), cutoff))


_warm: list[asyncio.Future] = []
_al: list[asyncio.Future] = []        # alerts run beside the minute loop, waiting out Telegram outages


async def patient_alerts() -> None:
    """The alerts round in its own task, patient with Telegram like a reply to a person.

    If connections to Telegram stall transiently, waiting here does not hold up the minute loop.
    """
    telegram.be_patient()
    try:
        await run_alerts()
    except Exception as e:  # noqa: BLE001 - an alert that failed must not cost anything else
        db.audit(None, "alerts_error", {"error": repr(e)[:300]})


async def warm_mechanics(top: int = 30, max_new: int = 10) -> int:
    """Read the mechanics of the pages with the most clicks over 3 days (only video pages; cached pages cost nothing)."""
    from . import keitaro, landing, mechanics, playbook
    f, to, _ = sem.period_range("3d")
    try:
        res = await keitaro.report(["offer_id"], f, to, [], limit=500)
    except keitaro.KeitaroError as e:
        db.audit(None, "mechanics_warm_error", {"error": str(e)[:300]})
        return 0
    rows = sorted((r for r in res.get("rows", []) if r.get("offer_id")), key=lambda r: -int(r.get("clicks") or 0))[:top]
    fresh = 0
    for r in rows:
        oid = int(r["offer_id"])
        try:
            o, path, files = await landing.main_file(oid)
            src = await keitaro.offer_file(oid, path)
        except (landing.LandingError, keitaro.KeitaroError):
            continue
        if playbook.detect(o.get("name") or "", src) not in ("vsl", "video_prelander") and "<video" not in src.lower():
            continue
        m = await mechanics.of(oid, src, files)
        if not m.get("cached"):
            fresh += 1
            if fresh >= max_new:
                break
    db.audit(None, "mechanics_warmed", {"offers": len(rows), "read_now": fresh})
    return fresh


def _subscribers(category: str) -> list[int]:
    return [int(u['tg_id']) for u in db.q("SELECT tg_id FROM users WHERE role IN ('owner','lead','buyer','viewer')")
            if notifications.allowed(int(u['tg_id']), category, opt_in=True)]


async def morning_digest(now: datetime) -> bool:
    """Retry undelivered recipients throughout the delivery hour."""
    today = str(now.date())
    if not notifications.category_enabled('notify_digest') or now.hour != int(db.get_setting('digest_hour') or 10) \
            or db.get_setting('last_digest_day') == today:
        return False
    try:
        await send_digest()
    except Exception as error:
        db.audit(None, 'digest_error', {'error_type': type(error).__name__})
        return False
    db.set_setting('last_digest_day', today)
    return True


async def send_digest() -> None:
    today = str(sem.today())
    scopes = {}
    if config.settings.group_mode:
        cmap = await keitaro.campaign_map()
        owned = {}
        for cid, campaign in cmap.items():
            for uid in await notifications.keitaro_targets(int(cid), campaign):
                if access.get_user(uid) and notifications.allowed(uid, 'notify_digest'):
                    owned.setdefault(uid, []).append(int(cid))
        scopes = {uid: notifications.CampaignScope(uid, ids) for uid, ids in owned.items()}
        problems = await analytics.find_problems(SYSTEM) if owned else []
    else:
        scopes = {uid: access.scope_for(uid) for uid in _subscribers('notify_digest')}
    failed = False
    for uid, scope in sorted(scopes.items()):
        if db.get_setting(f'last_digest_day:{uid}') == today or notifications.was_sent('morning_digest', today, uid):
            continue
        try:
            text = await digest.summary_text(scope, 'yesterday', 'Утренняя сводка')
            mine = [p for p in problems if int(p.get('campaign_id') or 0) in scope.campaign_ids] \
                if config.settings.group_mode else await analytics.find_problems(scope)
            if mine:
                text += '\n\n' + await digest.problems_text(scope, mine[:5])
            sent, _ = await notifications.deliver('morning_digest', today, uid, text,
                                                   [[bot.open_button(True, 'Открыть сводку', 'home')]])
            failed |= not sent
            if sent:
                db.set_setting(f'last_digest_day:{uid}', today)
        except Exception as error:
            db.audit(uid, 'digest_dm_error', {'error_type': type(error).__name__})
            failed = True
    if failed:
        raise telegram.TelegramError('Не доставлена утренняя сводка')


async def send_scheduled(r: dict) -> None:
    spec = db.jload(r["spec"], {})
    scope = access.scope_for(r["user_id"])
    if not scope.active:
        return
    text = await digest.report_text(spec, r["title"] or "Отчёт", scope)
    chat = int(r['user_id'])
    private = True
    try:
        await telegram.send(chat, text, keyboard=[[bot.open_button(private, "📊 Открыть отчёт", f"r_{r['id']}")]])
    except telegram.TelegramError as e:
        db.audit(r["user_id"], "scheduled_report_error", {"id": r["id"], "error": str(e)})


_KEITARO_NEXT = {
    'cr_drop': 'Сравните источники трафика и офферы с прошлой неделей.',
    'bots': 'Проверьте площадки, где выросла доля ботов.',
    'dead_offer': 'Проверьте лендинг, форму и постбек оффера.',
    'conversions_stopped': 'Проверьте постбек и доступность оффера.',
    'spend_no_leads': 'Сверьте расход, связку и работу формы.',
}


def _keitaro_key(problem: dict) -> str:
    key = f"keitaro:{problem['kind']}:{int(problem.get('campaign_id') or 0)}"
    if problem['kind'] == 'dead_offer':
        key += f":{problem.get('stream_id') or 0}:{problem.get('offer_id') or 0}"
    return key


async def run_alerts() -> None:
    probs = await analytics.find_problems(SYSTEM)
    await _keitaro_alerts(probs, owned=config.settings.group_mode)


async def _owned_alerts(probs: list[dict]) -> None:
    await _keitaro_alerts(probs, owned=True)


async def _keitaro_alerts(probs: list[dict], *, owned: bool) -> None:
    current = {_keitaro_key(p): p for p in probs if p['severity'] in ('bad', 'warn')}
    for key, p in current.items():
        notifications.observe(key, 'keitaro', p)
    cmap = await keitaro.campaign_map() if not owned and current else {}
    subscribers = _subscribers('notify_alerts') if not owned else []
    due = []
    for i in db.q("SELECT * FROM alert_incidents WHERE kind='keitaro' AND state='open' ORDER BY first_seen_at,incident_key"):
        key = i['incident_key']
        p = current.get(key)
        if p is None:
            notifications.resolve(key)
            continue
        cid = int(p.get('campaign_id') or 0)
        if owned:
            users = await notifications.keitaro_targets(cid)
        else:
            group = int((cmap.get(cid) or {}).get('group_id') or 0)
            users = [uid for uid in subscribers if access.scope_for(uid).allows_group(group)]
        users = notifications.pending(i, users, ALERT_COOLDOWN_H, opt_in=not owned)
        if users:
            due.append((i, p, users))
    # New incidents take priority over repeat reminders.
    due.sort(key=lambda entry: (entry[0]['last_notified_at'] is not None, entry[1]['severity'] != 'bad',
                                entry[0]['first_seen_at'], entry[0]['incident_key']))
    for i, p, users in due[:6]:
        badge, level = ('🔴', 'Критично') if p['severity'] == 'bad' else ('⚠️', 'Внимание')
        next_step = _KEITARO_NEXT.get(p['kind'], 'Проверьте кампанию и свежие метрики в отчёте.')
        text = header(badge, f"{level}: {p['title']}") + '\n' + esc(next_step) \
            + '\n' + details_block([esc(p['text'])])
        act_ids = []
        for uid in users:
            ok, m = await notifications.deliver('keitaro', i['generation'], uid, text)
            if not ok:
                continue
            sug = p.get('suggestion') or {}
            if not act_ids and sug.get('type') == 'disable_offer' and db.setting_bool('write_enabled'):
                try:
                    action = await actions.plan_disable_offer(SYSTEM, sug['stream_id'], sug['offer_id'],
                                                              'Оффер получает трафик без лидов, соседние конвертят')
                    act_ids.append(action['id'])
                except actions.ActionError:
                    pass
            db.exe('INSERT OR REPLACE INTO msg_links(chat_id,message_id,conv_id,text,meta,user_id) VALUES (?,?,NULL,?,?,?)',
                   (uid, m['message_id'], text, db.jdump({'actions': act_ids, 'alert': p, 'private': True}),
                    uid if owned else None))
            for aid in act_ids:
                db.exe('UPDATE actions SET chat_id=?,message_id=? WHERE id=?', (uid, m['message_id'], aid))
            await bot.render(uid, m['message_id'])


async def fb_account_alerts(changes: list[dict]) -> None:
    supplied = {str(c['id']): c for c in changes}
    for c in changes:
        fbtool.record_account_transition(c)
    grouped = {}
    for i in db.q("SELECT * FROM alert_incidents WHERE kind='fb_account' AND state='open' ORDER BY incident_key"):
        aid = i['incident_key'].split(':', 1)[1]
        account = db.one('SELECT * FROM fb_accounts WHERE id=?', (aid,))
        if not account and aid not in supplied:
            continue
        current = account['status'] if account else supplied[aid]['to']
        if not current or i['payload_hash'] != notifications.signature(current == '1'):
            continue
        name = (account or supplied[aid]).get('name') or aid
        line = header('✅', f'Восстановлено: {name}') if current == '1' else header('🔴', f'Недоступен: {name}',
                                                                                     fbtool.status_label(current))
        users = notifications.pending(i, notifications.targets({'account': aid}))
        if (i['last_notified_at'] or '') > notifications.utc_before(hours=6):
            # A recipient who missed the previous alert still gets an immediate retry.
            users = [uid for uid in users if not notifications.recently_sent('fb_account', uid, 6)]
        for uid in users:
            grouped.setdefault(uid, []).append((i['generation'], line))
    for uid, entries in grouped.items():
        text = header('⚠️' if any(line.startswith('🔴') for _, line in entries) else '✅',
                      'Статус аккаунтов FB') + '\n' + '\n\n'.join(line for _, line in entries)
        try:
            await telegram.send(uid, text)
        except telegram.TelegramError as error:
            for key, _ in entries:
                notifications.record('fb_account', key, uid, 'failed', error)
            continue
        for key, _ in entries:
            notifications.record('fb_account', key, uid, 'sent')


async def fb_ad_alerts() -> None:
    # Backfill incidents for rows written before delivery telemetry was introduced.
    for row in db.q("""SELECT ad_id,effective_status FROM fb_ads
                       WHERE effective_status IN ('DISAPPROVED','WITH_ISSUES')
                       AND COALESCE(prev_effective_status,'') NOT IN ('',effective_status)"""):
        key = f"fb_ad:{row['ad_id']}:{row['effective_status']}"
        if not notifications.incident(key):
            notifications.observe(key, 'fb_ad', row['effective_status'])
    rows = db.q("""SELECT a.*, i.incident_key, i.generation, i.first_seen_at,
                COALESCE((SELECT SUM(s.spend) FROM fb_stats s WHERE s.ad_id=a.ad_id AND s.day>=?),0) AS recent_spend
                FROM fb_ads a JOIN alert_incidents i ON i.incident_key='fb_ad:' || a.ad_id || ':' || a.effective_status
                WHERE i.state='open'
                ORDER BY i.first_seen_at DESC,recent_spend DESC,a.ad_id""",
                ((sem.today() - timedelta(days=1)).isoformat(),))
    due = []
    for r in rows:
        pending = notifications.pending(r, notifications.targets(r))
        if pending:
            due.append((r, pending))
    for r, pending in due[:5]:
        denied = r['effective_status'] == 'DISAPPROVED'
        status = 'Критично: объявление отклонено' if denied else 'Внимание: проблема с объявлением'
        text = header('🔴' if denied else '⚠️', status, r.get('name')) + '\n' \
            + 'Откройте объявление в Ads Manager и проверьте причину.' + '\n' \
            + details_block([kv_block([('Кампания', r.get('campaign_name')), ('Адсет', r.get('adset_name')),
                                       ('Кабинет', r.get('ad_account_name')), ('ID объявления', r['ad_id'])])])
        for uid in pending:
            await notifications.deliver('fb_ad', r['generation'], uid, text)
