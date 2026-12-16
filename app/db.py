"""SQLite storage (WAL). One shared connection guarded by a lock: the write volume is tiny."""
import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from . import config

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  tg_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, last_name TEXT,
  role TEXT NOT NULL DEFAULT 'pending', groups TEXT NOT NULL DEFAULT '[]',
  created_at TEXT, last_seen TEXT, prefs TEXT NOT NULL DEFAULT '{}', asked_access INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS conversations (
  id TEXT PRIMARY KEY, surface TEXT, chat_id INTEGER, user_id INTEGER, title TEXT,
  created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, conv_id TEXT, role TEXT, content TEXT, meta TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_messages_conv ON messages(conv_id, id);
CREATE TABLE IF NOT EXISTS msg_links (
  chat_id INTEGER, message_id INTEGER, conv_id TEXT, text TEXT, meta TEXT, user_id INTEGER,
  PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS reports (
  id TEXT PRIMARY KEY, user_id INTEGER, title TEXT, spec TEXT, created_at TEXT,
  saved INTEGER NOT NULL DEFAULT 0, schedule TEXT, last_sent TEXT
);
CREATE TABLE IF NOT EXISTS actions (
  id TEXT PRIMARY KEY, kind TEXT, status TEXT, risk TEXT, created_by INTEGER, approved_by INTEGER,
  applied_by INTEGER, entity_type TEXT, entity_id TEXT, campaign_id INTEGER, group_id INTEGER,
  title TEXT, reason TEXT, payload TEXT, before TEXT, after TEXT, fingerprint TEXT,
  chat_id INTEGER, message_id INTEGER, conv_id TEXT, created_at TEXT, updated_at TEXT,
  applied_at TEXT, error TEXT, rollback_of TEXT
);
CREATE INDEX IF NOT EXISTS ix_actions_status ON actions(status, created_at);
CREATE INDEX IF NOT EXISTS ix_actions_rollback_of ON actions(rollback_of) WHERE rollback_of IS NOT NULL;
CREATE TABLE IF NOT EXISTS notification_deliveries (
  id INTEGER PRIMARY KEY, ts_utc TEXT NOT NULL, kind TEXT NOT NULL, dedup_key TEXT NOT NULL,
  recipient_id INTEGER NOT NULL, status TEXT NOT NULL, error TEXT
);
CREATE INDEX IF NOT EXISTS ix_notification_deliveries_time ON notification_deliveries(ts_utc);
CREATE INDEX IF NOT EXISTS ix_notification_deliveries_key
  ON notification_deliveries(kind, dedup_key, recipient_id, status, ts_utc);
CREATE TABLE IF NOT EXISTS alert_incidents (
  incident_key TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('open','resolved')),
  first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, last_notified_at TEXT,
  notify_count INTEGER NOT NULL DEFAULT 0, payload_hash TEXT, resolved_at TEXT, generation TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_alert_incidents_kind ON alert_incidents(kind, state);
CREATE TABLE IF NOT EXISTS alert_incident_recipients (
  incident_key TEXT NOT NULL, generation TEXT NOT NULL, recipient_id INTEGER NOT NULL, sent_at TEXT NOT NULL,
  PRIMARY KEY (incident_key, generation, recipient_id)
);
CREATE TRIGGER IF NOT EXISTS notification_incident_receipt
AFTER INSERT ON notification_deliveries
WHEN NEW.status='sent' AND EXISTS(SELECT 1 FROM alert_incidents WHERE generation=NEW.dedup_key)
BEGIN
  INSERT OR REPLACE INTO alert_incident_recipients(incident_key,generation,recipient_id,sent_at)
    SELECT incident_key,generation,NEW.recipient_id,NEW.ts_utc FROM alert_incidents WHERE generation=NEW.dedup_key;
  UPDATE alert_incidents SET last_notified_at=NEW.ts_utc, notify_count=notify_count+1
    WHERE generation=NEW.dedup_key;
END;
CREATE UNIQUE INDEX IF NOT EXISTS ix_alert_incidents_generation ON alert_incidents(generation);
CREATE TABLE IF NOT EXISTS alerts (key TEXT PRIMARY KEY, kind TEXT, last_sent_at TEXT, count INTEGER DEFAULT 0, payload TEXT);
CREATE TABLE IF NOT EXISTS llm_usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, ts TEXT, model TEXT,
  prompt_tokens INTEGER, completion_tokens INTEGER, cost REAL, purpose TEXT
);
CREATE INDEX IF NOT EXISTS ix_llm_usage_ts ON llm_usage(ts);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, user_id INTEGER, conv_id TEXT, status TEXT, progress TEXT, result TEXT,
  created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS fb_accounts (id TEXT PRIMARY KEY, name TEXT, status TEXT, prev_status TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS fb_bulka_bindings (
  account TEXT PRIMARY KEY, external_id TEXT NOT NULL UNIQUE, meta_profile_id TEXT NOT NULL, bound_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fb_bulka_manual_cabinets (
  external_id TEXT NOT NULL, cabinet TEXT NOT NULL UNIQUE, legacy_account TEXT NOT NULL,
  meta_profile_id TEXT NOT NULL, expected_cabinets TEXT NOT NULL, PRIMARY KEY(external_id,cabinet)
);
CREATE TABLE IF NOT EXISTS fb_bulka_metrics (
  profile TEXT NOT NULL, ad_id TEXT NOT NULL, day TEXT NOT NULL, cabinet TEXT NOT NULL,
  ad TEXT NOT NULL, metrics TEXT NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY(profile, day, ad_id)
);
CREATE TABLE IF NOT EXISTS fbtool_shared_metrics (
  profile TEXT NOT NULL, ad_id TEXT NOT NULL, day TEXT NOT NULL, ad TEXT NOT NULL, metrics TEXT NOT NULL,
  PRIMARY KEY(profile, day, ad_id)
);
CREATE INDEX IF NOT EXISTS ix_fbtool_shared_profile_ad_day ON fbtool_shared_metrics(profile,ad_id,day DESC);
CREATE TABLE IF NOT EXISTS bulka_launch_plans (
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, request_id TEXT NOT NULL, request_fingerprint TEXT NOT NULL,
  spec TEXT NOT NULL, status TEXT NOT NULL, provider_plan_id TEXT UNIQUE, provider_hash TEXT,
  job_id TEXT, receipt TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, expires_at REAL NOT NULL,
  UNIQUE(user_id, request_id)
);
CREATE TABLE IF NOT EXISTS bulka_launch_requests (
  user_id INTEGER NOT NULL, request_id TEXT NOT NULL, plan_id TEXT NOT NULL REFERENCES bulka_launch_plans(id),
  PRIMARY KEY(user_id, request_id)
);
CREATE TABLE IF NOT EXISTS bulka_delivery_consents (
  plan_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, version INTEGER NOT NULL, review_hash TEXT NOT NULL,
  approved_at REAL NOT NULL, deadline REAL NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
  next_at REAL, attempts INTEGER NOT NULL DEFAULT 0, lease TEXT, lease_until REAL, finished_at REAL,
  evidence TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_bulka_delivery_due ON bulka_delivery_consents(next_at) WHERE next_at IS NOT NULL;
INSERT OR IGNORE INTO bulka_launch_requests(user_id,request_id,plan_id)
  SELECT user_id,request_id,id FROM bulka_launch_plans;
CREATE TABLE IF NOT EXISTS fb_ads (
  ad_id TEXT PRIMARY KEY, account_id TEXT, ad_account_id TEXT, ad_account_name TEXT, currency TEXT,
  name TEXT, status TEXT, effective_status TEXT, prev_effective_status TEXT,
  adset_id TEXT, adset_name TEXT, adset_status TEXT, campaign_id TEXT, campaign_name TEXT, campaign_status TEXT,
  buyer_tag TEXT, pixel TEXT, thumbnail TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS fb_stats (
  ad_id TEXT, day TEXT, spend REAL, impressions INTEGER, clicks INTEGER, link_clicks INTEGER,
  leads_fb INTEGER, currency TEXT, updated_at TEXT, PRIMARY KEY (ad_id, day)
);
CREATE TABLE IF NOT EXISTS fb_quota (day TEXT PRIMARY KEY, used INTEGER DEFAULT 0, left_reported INTEGER);
CREATE TABLE IF NOT EXISTS fb_ad_account_limits (
  fb_profile TEXT NOT NULL, ad_account_id TEXT NOT NULL,
  daily_spend_limit TEXT, daily_spend_remaining TEXT, spend_cap TEXT, currency TEXT,
  dsl_status TEXT NOT NULL, source_synced_at TEXT, stale INTEGER NOT NULL,
  source_error TEXT, updated_at REAL NOT NULL,
  PRIMARY KEY (fb_profile, ad_account_id)
);
CREATE TABLE IF NOT EXISTS fb_daily_limit_sync (
  fb_profile TEXT PRIMARY KEY, attempted_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS invites (
  token TEXT PRIMARY KEY, role TEXT, groups TEXT, label TEXT, created_by INTEGER, created_at TEXT,
  used_by INTEGER, used_at TEXT, revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, user_id INTEGER, event TEXT, details TEXT);
CREATE TABLE IF NOT EXISTS player_mechanics (sig TEXT PRIMARY KEY, offer_id INTEGER, data TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS offer_notes (
  id INTEGER PRIMARY KEY AUTOINCREMENT, offer_id INTEGER, note TEXT, user_id INTEGER, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_offer_notes ON offer_notes(offer_id, id);
-- FB autopilot (zaliv.md): only campaigns launched by us or handed over explicitly are ever touched
CREATE TABLE IF NOT EXISTS fb_launches (
  id INTEGER PRIMARY KEY AUTOINCREMENT, upload_id TEXT, account TEXT, ad_accounts TEXT, keitaro_campaign_id INTEGER,
  campaigns_before TEXT, created_by INTEGER, created_at TEXT, resolved_at TEXT, campaigns TEXT, dry_run INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS fb_batches (
  id TEXT PRIMARY KEY, account TEXT, keitaro_campaign_id INTEGER, campaign_name TEXT, jobs TEXT, status TEXT,
  created_by INTEGER, created_at TEXT, finished_at TEXT
);
CREATE TABLE IF NOT EXISTS fb_launch_jobs (
  job_key TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES fb_batches(id), slot_index INTEGER NOT NULL,
  stage_status TEXT NOT NULL, verification_reason TEXT, submitted_at TEXT, reconciled_at TEXT, upload_id TEXT,
  UNIQUE (batch_id, slot_index)
);
CREATE TABLE IF NOT EXISTS fb_cabinets (
  account TEXT, ad_account TEXT, user_id INTEGER, name TEXT, account_name TEXT, added_at TEXT,
  PRIMARY KEY (account, ad_account)
);
CREATE TABLE IF NOT EXISTS fb_campaigns (
  campaign_id TEXT PRIMARY KEY, account TEXT, ad_account TEXT, name TEXT, keitaro_campaign_id INTEGER,
  launch_id INTEGER, managed INTEGER DEFAULT 1, dup_enabled INTEGER DEFAULT 0, copies_per_day INTEGER DEFAULT 1,
  stopped_reason TEXT, created_by INTEGER, created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS fb_adsets (
  adset_id TEXT PRIMARY KEY, campaign_id TEXT, account TEXT, ad_account TEXT, name TEXT,
  bundle TEXT, is_copy INTEGER DEFAULT 0, copy_number INTEGER DEFAULT 0, copy_verdict TEXT,
  stage TEXT DEFAULT 'new', ad_paused_at TEXT, delete_approved_at TEXT, deleted_at TEXT,
  unprofitable_streak INTEGER DEFAULT 0, test_copies INTEGER DEFAULT 0, launch_at TEXT,
  hold_until TEXT, first_seen_at TEXT, last_check_at TEXT, last_spend REAL, last_leads INTEGER, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS fb_proposals (
  id TEXT PRIMARY KEY, adset_id TEXT, ad_id TEXT, campaign_id TEXT, account TEXT, action TEXT, rule TEXT,
  reason TEXT, text TEXT, fingerprint TEXT, stage TEXT, wait_days INTEGER, stats TEXT, status TEXT,
  created_at TEXT, decided_by INTEGER, decided_at TEXT, reply TEXT, executed_at TEXT, result TEXT, error TEXT,
  chat_id INTEGER, message_id INTEGER, recheck_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_fb_proposals ON fb_proposals(status, adset_id);
CREATE TABLE IF NOT EXISTS fb_journal (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, event TEXT, campaign_id TEXT, campaign_name TEXT,
  adset_id TEXT, adset_name TEXT, ad_id TEXT, is_copy INTEGER, copy_number INTEGER, launched_at TEXT, status TEXT,
  spend REAL, leads_fb INTEGER, leads INTEGER, cpl REAL, sales INTEGER, revenue REAL, profit REAL, roi REAL,
  proposed TEXT, needs_confirmation INTEGER, reply TEXT, executed TEXT, reason TEXT, result TEXT, error TEXT,
  next_check_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_fb_journal ON fb_journal(ts);
CREATE INDEX IF NOT EXISTS ix_fb_journal_adset ON fb_journal(adset_id, event);
CREATE TABLE IF NOT EXISTS fb_launch_plans (
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, request_hash TEXT NOT NULL,
  plan TEXT NOT NULL, jobs TEXT NOT NULL, expires_at REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'prepared', batch_id TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_fb_launch_plans_user ON fb_launch_plans(user_id, expires_at);
CREATE TABLE IF NOT EXISTS ask_jobs (
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, conv_id TEXT NOT NULL,
  payload TEXT NOT NULL, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_ask_jobs_user ON ask_jobs(user_id);
CREATE TABLE IF NOT EXISTS rule_presets (
  id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, name TEXT NOT NULL, visibility TEXT NOT NULL DEFAULT 'private',
  archived_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  draft_config TEXT NOT NULL, draft_revision INTEGER NOT NULL DEFAULT 1, legacy_key TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS ix_rule_presets_owner ON rule_presets(owner_id, archived_at);
CREATE TABLE IF NOT EXISTS rule_preset_versions (
  id TEXT PRIMARY KEY, preset_id TEXT NOT NULL, number INTEGER NOT NULL, config TEXT NOT NULL,
  legacy INTEGER NOT NULL DEFAULT 0, config_hash TEXT NOT NULL, created_by INTEGER NOT NULL, created_at TEXT NOT NULL,
  UNIQUE(preset_id, number)
);
CREATE TABLE IF NOT EXISTS rule_limits (
  user_id INTEGER PRIMARY KEY, config TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
  updated_by INTEGER NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rule_campaign_context (
  keitaro_campaign_id INTEGER PRIMARY KEY, group_id INTEGER, context TEXT NOT NULL, state TEXT, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rule_assignment_previews (
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, version_id TEXT NOT NULL, payload TEXT NOT NULL,
  expires_at REAL NOT NULL, created_at TEXT NOT NULL, applied_at TEXT, result TEXT
);
CREATE TABLE IF NOT EXISTS rule_assignment_requests (
  user_id INTEGER NOT NULL, idempotency_key TEXT NOT NULL, preview_id TEXT NOT NULL, result TEXT NOT NULL,
  created_at TEXT NOT NULL, PRIMARY KEY(user_id, idempotency_key)
);
CREATE TABLE IF NOT EXISTS rule_preset_defaults (
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, keitaro_campaign_id INTEGER,
  context TEXT NOT NULL DEFAULT '{}', context_hash TEXT NOT NULL, version_id TEXT NOT NULL, created_at TEXT NOT NULL,
  UNIQUE(user_id, context_hash)
);
CREATE TABLE IF NOT EXISTS policy_copy_reservations (
  id TEXT PRIMARY KEY, campaign_id TEXT, adset_id TEXT, owner_id INTEGER, version_id TEXT,
  policy_revision INTEGER, copies INTEGER, budget REAL, status TEXT, created_ids TEXT,
  start_at TEXT, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_policy_copy_source_active ON policy_copy_reservations(adset_id)
  WHERE status IN ('reserved','unknown');
"""

DEFAULT_SETTINGS = {
    "write_enabled": "1",        # «Только чтение» выключает любые изменения трекера и FB
    "digest_enabled": "1",
    "digest_hour": "10",
    "alerts_enabled": "1",
    "notify_autopilot_empty": "0",
    "fb_digest_send_empty": "0",
    "daily_budget_usd": "10",    # общий лимит на ИИ в сутки
    "user_daily_budget_usd": "3",
    "fbtool_enabled": "1",
    "fb_dsl_auto_sync": "1",
    "min_clicks": "300",         # порог «мало данных» для сравнения плейсментов и офферов
    "owner_groups": "",          # группы кампаний Keitaro, которые принадлежат овнеру (не баерам), через запятую
    "group_chat_id": "",         # группа команды в Telegram; пусто = из GROUP_CHAT_ID, 0 = не подключена
    "access_requests_in_group": "0",   # дублировать заявки на доступ в группу (кроме лички овнеров)
    "team_notes": "",            # особенности данных команды для ИИ
    "vsl_min_viewers": "300",    # зрителей с данными о видео, чтобы тестировать момент оффера на VSL
    "fb_autopilot": "1",         # правила zaliv.md: проверки, предложения, 00:00 / 03:00 / 14:00
    "fb_check_every_min": "30",  # п. 7: каждые 30-60 минут
    "fb_rules": "",              # JSON с порогами, перекрывает значения по умолчанию из rules.DEFAULTS
}


COLUMNS = [
    ("rule_presets", "draft_name", "TEXT"),
    ("rule_preset_versions", "name", "TEXT"),
    ("fb_campaigns", "rule_version_id", "TEXT"),
    ("fb_campaigns", "rule_mode", "TEXT NOT NULL DEFAULT 'auto'"),
    ("fb_campaigns", "rule_revision", "INTEGER NOT NULL DEFAULT 0"),
    ("fb_campaigns", "rule_cycle_handling", "TEXT NOT NULL DEFAULT 'preserve'"),
    ("fb_campaigns", "rule_assigned_by", "INTEGER"),
    ("fb_campaigns", "rule_assigned_at", "TEXT"),
    ("fb_adsets", "rule_cycle_config", "TEXT"),
    ("fb_adsets", "rule_cycle_version_id", "TEXT"),
    ("fb_adsets", "rule_cycle_mode", "TEXT"),
    ("fb_adsets", "policy_daily_budget", "REAL"),
    ("fb_proposals", "policy_version_id", "TEXT"),
    ("fb_proposals", "policy_revision", "INTEGER"),
    ("fb_proposals", "rule_key", "TEXT"),
    ("fb_journal", "policy_version_id", "TEXT"),
    ("fb_journal", "policy_revision", "INTEGER"),
    ("fb_journal", "rule_key", "TEXT"),
    ("fb_adsets", "last_ad_status", "TEXT"),
    ("fb_adsets", "profit_hold_started_at", "TEXT"),
    ("fb_adsets", "profit_hold_until", "TEXT"),
    ("fb_adsets", "profit_positive_since", "TEXT"),
    ("fb_adsets", "copy_source_id", "TEXT"),
    ("fb_batches", "beat_at", "TEXT"),       # the running process touches it on every step: the Mini App's pulse
    ("fb_batches", "parent_plan_id", "TEXT"),
    ("fb_batches", "chunk_index", "INTEGER NOT NULL DEFAULT 1"),
    ("fb_batches", "chunk_total", "INTEGER NOT NULL DEFAULT 1"),
    ("fb_campaigns", "deleted_at", "TEXT"),  # the autopilot deleted it once nothing was left in it
]


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def conn() -> sqlite3.Connection:
    global _conn
    with _lock:
        if _conn is None:
            path = config.settings.db_path
            if path != ":memory:":
                os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            c = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA busy_timeout=5000")
            c.executescript(SCHEMA)
            c.execute("BEGIN IMMEDIATE")
            with c:
                for table, col, decl in COLUMNS:          # columns added after a table first shipped
                    if col not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
                        c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                c.execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_fb_batch_plan_chunk ON fb_batches(parent_plan_id,chunk_index)")
                c.execute("CREATE INDEX IF NOT EXISTS ix_fb_batch_account_status ON fb_batches(account,status)")
                c.execute("CREATE INDEX IF NOT EXISTS ix_fb_job_upload ON fb_launch_jobs(upload_id) WHERE upload_id IS NOT NULL")
                for k, v in DEFAULT_SETTINGS.items():
                    c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
            _conn = c
        return _conn


def reset() -> None:
    """Tests: drop the cached connection so a new DB_PATH takes effect."""
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
        _conn = None


def q(sql: str, args=()) -> list[dict]:
    with _lock:
        return [dict(r) for r in conn().execute(sql, args).fetchall()]


def one(sql: str, args=()) -> dict | None:
    with _lock:
        r = conn().execute(sql, args).fetchone()
        return dict(r) if r else None


def exe(sql: str, args=()) -> int:
    with _lock:
        cur = conn().execute(sql, args)
        return cur.lastrowid or cur.rowcount


@contextmanager
def transaction(*, rollback: bool = False):
    """A synchronous transaction; callers must not await while holding the connection."""
    with _lock:
        c = conn()
        nested = c.in_transaction
        c.execute("SAVEPOINT pilot_transaction" if nested else "BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            if nested:
                c.execute("ROLLBACK TO pilot_transaction")
                c.execute("RELEASE pilot_transaction")
            else:
                c.execute("ROLLBACK")
            raise
        else:
            if nested:
                if rollback:
                    c.execute("ROLLBACK TO pilot_transaction")
                c.execute("RELEASE pilot_transaction")
            else:
                c.execute("ROLLBACK" if rollback else "COMMIT")


def many(sql: str, rows) -> None:
    with _lock:
        c = conn()
        c.execute("BEGIN")
        try:
            c.executemany(sql, rows)
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise


def group_chat_id() -> int:
    """Team group in Telegram: DB setting (set when an owner adds the bot) or GROUP_CHAT_ID; 0 = none."""
    if not config.settings.group_mode:
        return 0
    v = (get_setting("group_chat_id") or "").strip()
    if v.lstrip("-").isdigit():
        return int(v)
    return int(config.settings.group_chat_id or 0)


def get_setting(key: str, default: str = "") -> str:
    r = one("SELECT value FROM settings WHERE key=?", (key,))
    return r["value"] if r and r["value"] is not None else DEFAULT_SETTINGS.get(key, default)


def set_setting(key: str, value) -> None:
    exe("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)))


def setting_bool(key: str) -> bool:
    return get_setting(key) == "1"


def setting_float(key: str, default: float = 0.0) -> float:
    try:
        return float(get_setting(key))
    except (TypeError, ValueError):
        return default


def daily_limit_amount(value) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    text = str(value).strip()
    if len(text) > 100 or not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", text):
        return None
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount < 0 or abs(amount.as_tuple().exponent) > 100:
        return None
    return amount


def jload(s, default=None):
    if s in (None, ""):
        return default
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return default


def jdump(o) -> str:
    return json.dumps(o, ensure_ascii=False, separators=(",", ":"), default=str)


def audit(user_id, event: str, details=None) -> None:
    exe("INSERT INTO audit(ts, user_id, event, details) VALUES (?, ?, ?, ?)",
        (now(), user_id, event, jdump(details or {})))
