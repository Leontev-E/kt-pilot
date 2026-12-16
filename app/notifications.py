"""Private recipients for campaign automation. Delivery never falls back to a group."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from uuid import uuid4

from . import access, cabinets, config, db, telegram


def administrators() -> set[int]:
    return {int(u['tg_id']) for u in access.owners()} | set(config.settings.owners)


def targets(context: dict | object | None = None, fallback: bool = True) -> set[int]:
    row = dict(context) if isinstance(context, dict) else vars(context) if context is not None else {}
    if row.get('adset_id') and not row.get('campaign_id'):
        row = {**(db.one('SELECT * FROM fb_adsets WHERE adset_id=?', (str(row['adset_id']),)) or {}), **row}
    campaign = db.one('SELECT * FROM fb_campaigns WHERE campaign_id=?', (str(row.get('campaign_id') or ''),)) or {}
    account = str(row.get('account') or row.get('account_id') or campaign.get('account') or '')
    ad = str(row.get('ad_account') or row.get('ad_account_id') or campaign.get('ad_account') or '')
    cabinet = cabinets.owner_of(account, ad) if account and ad else None
    if cabinet:
        uid = int(cabinet['user_id'])
        return {uid} if uid > 0 and access.scope_for(uid).active else administrators() if fallback else set()
    uid = int(campaign.get('created_by') or row.get('created_by') or row.get('user_id') or 0)
    if uid > 0 and access.scope_for(uid).active:
        return {uid}
    if account and not ad:
        owners = {int(r['user_id']) for r in db.q('SELECT user_id FROM fb_cabinets WHERE account=?', (account,))
                  if access.scope_for(int(r['user_id'])).active}
        if owners:
            return owners
    return administrators() if fallback else set()


def partition(**sections: list) -> dict[int, dict[str, list]]:
    result = {}
    for name, rows in sections.items():
        for row in rows:
            context = row[0] if isinstance(row, tuple) else row
            for uid in targets(context):
                result.setdefault(uid, {key: [] for key in sections})[name].append(row)
    return result


async def send(users, text: str, keyboard: list | None = None) -> bool:
    ids = sorted({int(uid) for uid in users if int(uid) > 0})
    ok = bool(ids)
    for uid in ids:
        try:
            await telegram.send(uid, text, keyboard=keyboard)
        except telegram.TelegramError as error:
            db.audit(uid, 'private_notification_unsent', {'error': str(error)[:200]})
            ok = False
    return ok


async def keitaro_targets(campaign_id: int, campaign: dict | None = None) -> set[int]:
    from . import keitaro
    rows = db.q('SELECT * FROM fb_campaigns WHERE keitaro_campaign_id=?', (int(campaign_id),))
    known = set().union(*(targets(row, fallback=False) for row in rows))
    if known:
        return known
    if campaign is None:
        campaign = await keitaro.campaign(int(campaign_id)) if campaign_id else None
    group = int((campaign or {}).get('group_id') or 0)
    people = {int(u['tg_id']) for u in db.q("SELECT * FROM users WHERE role IN ('buyer','lead','owner')")
              if group and group in access.scope_for(u['tg_id']).groups}
    return people or administrators()


class CampaignScope(access.Scope):
    """Restrict even an administrator's automatic report to the campaigns they own."""
    def __init__(self, uid: int, campaign_ids: list[int]):
        super().__init__(uid, 'owner')
        self.campaign_ids = sorted(set(campaign_ids))

    def report_filters(self) -> list[dict]:
        return [{'name': 'campaign_id', 'operator': 'IN_LIST', 'expression': self.campaign_ids or [-1]}]


PREFERENCE_KEYS = ('notify_digest', 'notify_alerts', 'notify_autopilot_empty')
_LEGACY_SETTING = {'notify_digest': 'digest_enabled', 'notify_alerts': 'alerts_enabled'}


def category_enabled(category: str) -> bool:
    legacy = _LEGACY_SETTING[category]
    return db.get_setting(category) != '0' and db.setting_bool(legacy)


def allowed(uid: int | None, category: str, *, opt_in: bool = False) -> bool:
    user = access.get_user(uid) if uid is not None else None
    prefs = (user or {}).get('prefs') or {}
    if category == 'notify_autopilot_empty':
        if not allowed(uid, 'notify_digest', opt_in=opt_in):
            return False
        return prefs.get(category, db.setting_bool(category) or db.setting_bool('fb_digest_send_empty'))
    if not category_enabled(category):
        return False
    if category in prefs:
        return prefs[category] is True
    return access.notify_enabled(user) if opt_in else prefs.get('notify') is not False


def preference_view(uid: int) -> dict:
    return {key: allowed(uid, key, opt_in=not config.settings.group_mode) for key in PREFERENCE_KEYS}


def update_preferences(uid: int, changes: dict) -> None:
    user = access.get_user(uid)
    prefs = dict((user or {}).get('prefs') or {})
    for key, value in changes.items():
        if value is None:
            prefs.pop(key, None)
        else:
            prefs[key] = value
    db.exe('UPDATE users SET prefs=? WHERE tg_id=?', (db.jdump(prefs), uid))


def utc_before(*, hours=0, days=0) -> str:
    now = datetime.fromisoformat(db.now().replace("Z", "+00:00"))
    return (now - timedelta(days=days, hours=hours)).strftime('%Y-%m-%dT%H:%M:%SZ')


def prune_deliveries() -> None:
    cutoff = utc_before(days=30)
    db.exe('DELETE FROM notification_deliveries WHERE ts_utc < ?', (cutoff,))
    # Open incidents keep their recipient receipts even after telemetry expires.
    db.exe('''DELETE FROM alert_incident_recipients
              WHERE NOT EXISTS (SELECT 1 FROM alert_incidents i WHERE i.generation=alert_incident_recipients.generation)
                 OR EXISTS (SELECT 1 FROM alert_incidents i WHERE i.generation=alert_incident_recipients.generation
                       AND i.state='resolved' AND i.resolved_at < ?)''', (cutoff,))
    db.exe("DELETE FROM alert_incidents WHERE state='resolved' AND resolved_at < ?", (cutoff,))
    db.exe('''DELETE FROM alert_incident_recipients
              WHERE NOT EXISTS (SELECT 1 FROM alert_incidents i WHERE i.generation=alert_incident_recipients.generation)''')


def record(kind: str, key: str, uid: int, status: str, error: Exception | None = None) -> None:
    db.exe('''INSERT INTO notification_deliveries(ts_utc,kind,dedup_key,recipient_id,status,error)
              VALUES(?,?,?,?,?,?)''', (db.now(), kind, key, uid, status, type(error).__name__ if error else None))


def was_sent(kind: str, key: str, uid: int, hours: int | None = None) -> bool:
    return bool(db.one('''SELECT 1 FROM notification_deliveries
                        WHERE kind=? AND dedup_key=? AND recipient_id=? AND status='sent' AND ts_utc>=? LIMIT 1''',
                       (kind, key, uid, utc_before(hours=hours) if hours is not None else '')))


def recently_sent(kind: str, uid: int, hours: int) -> bool:
    return bool(db.one('''SELECT 1 FROM notification_deliveries
                        WHERE kind=? AND recipient_id=? AND status='sent' AND ts_utc>=? LIMIT 1''',
                       (kind, uid, utc_before(hours=hours))))


async def deliver(kind: str, key: str, uid: int, text: str, keyboard: list | None = None) -> tuple[bool, dict | None]:
    try:
        message = await telegram.send(uid, text, keyboard=keyboard)
    except telegram.TelegramError as error:
        record(kind, key, uid, 'failed', error)
        return False, None
    record(kind, key, uid, 'sent')
    return True, message


def signature(payload) -> str:
    return hashlib.sha256(db.jdump(payload).encode()).hexdigest()


def observe(key: str, kind: str, payload, *, replace: bool = False) -> None:
    now, digest = db.now(), signature(payload)
    db.exe('''INSERT INTO alert_incidents(incident_key,kind,state,first_seen_at,last_seen_at,payload_hash,generation)
              VALUES(?,?,'open',?,?,?,?)
              ON CONFLICT(incident_key) DO UPDATE SET state='open',last_seen_at=excluded.last_seen_at,
                 payload_hash=excluded.payload_hash,resolved_at=NULL,
                 first_seen_at=CASE WHEN state='resolved' OR ? THEN excluded.first_seen_at ELSE first_seen_at END,
                 generation=CASE WHEN state='resolved' OR ? THEN excluded.generation ELSE generation END,
                 last_notified_at=CASE WHEN state='resolved' THEN NULL ELSE last_notified_at END,
                 notify_count=CASE WHEN state='resolved' OR ? THEN 0 ELSE notify_count END''',
           (key, kind, now, now, digest, uuid4().hex, replace, replace, replace))


def incident(key: str) -> dict | None:
    return db.one('SELECT * FROM alert_incidents WHERE incident_key=?', (key,))


def resolve(key: str) -> None:
    db.exe("UPDATE alert_incidents SET state='resolved', resolved_at=? WHERE incident_key=? AND state='open'",
           (db.now(), key))


def pending(i: dict, recipients, repeat_hours: int | None = None, *, opt_in=False) -> list[int]:
    delivered = {r['recipient_id']: r['sent_at'] for r in db.q(
        'SELECT recipient_id,sent_at FROM alert_incident_recipients WHERE incident_key=? AND generation=?',
        (i['incident_key'], i['generation']))}
    cutoff = utc_before(hours=repeat_hours) if repeat_hours is not None else ''
    return sorted(uid for uid in recipients if allowed(uid, 'notify_alerts', opt_in=opt_in)
                  and (uid not in delivered or delivered[uid] <= cutoff))
