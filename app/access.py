"""Users, roles and data scope. Buyer = Keitaro campaign group."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qsl

from . import config, db

ROLES = {
    "owner": "Овнер",
    "lead": "Тимлид",
    "buyer": "Баер",
    "viewer": "Наблюдатель",
    "pending": "Без доступа",
}


@dataclass
class Scope:
    user_id: int
    role: str
    groups: set[int] = field(default_factory=set)

    @property
    def all(self) -> bool:
        return self.role == "owner"

    @property
    def active(self) -> bool:
        return self.role in ("owner", "lead", "buyer", "viewer")

    @property
    def can_write(self) -> bool:
        return self.role in ("owner", "lead", "buyer")

    @property
    def can_approve(self) -> bool:
        return self.role in ("owner", "lead")

    def allows_group(self, group_id) -> bool:
        if self.all:
            return True
        try:
            return int(group_id or 0) in self.groups
        except (TypeError, ValueError):
            return False

    def report_filters(self) -> list[dict]:
        """Filter injected into every Keitaro report for this user (enforced in code, not by the model)."""
        if self.all:
            return []
        ids = sorted(self.groups) or [-1]
        return [{"name": "campaign_group_id", "operator": "IN_LIST", "expression": ids}]


def get_user(tg_id: int) -> dict | None:
    u = db.one("SELECT * FROM users WHERE tg_id=?", (int(tg_id),))
    if u:
        u["groups"] = db.jload(u["groups"], [])
        u["prefs"] = db.jload(u["prefs"], {})
    return u


def touch_user(tg: dict) -> dict:
    """Create or refresh a user from a Telegram user object."""
    tid = int(tg["id"])
    u = get_user(tid)
    if u is None:
        role = "owner" if tid in config.settings.owners else "pending"
        db.exe("INSERT INTO users(tg_id, username, first_name, last_name, role, groups, created_at, last_seen) "
               "VALUES (?, ?, ?, ?, ?, '[]', ?, ?)",
               (tid, tg.get("username"), tg.get("first_name"), tg.get("last_name"), role, db.now(), db.now()))
    else:
        role = u["role"]
        if tid in config.settings.owners and role != "owner":
            role = "owner"
        db.exe("UPDATE users SET username=?, first_name=?, last_name=?, last_seen=?, role=? WHERE tg_id=?",
               (tg.get("username"), tg.get("first_name"), tg.get("last_name"), db.now(), role, tid))
    return get_user(tid)


def scope_for(tg_id: int) -> Scope:
    u = get_user(tg_id)
    if not u:
        return Scope(int(tg_id), "owner" if int(tg_id) in config.settings.owners else "pending")
    return Scope(int(tg_id), u["role"], {int(g) for g in u["groups"] if str(g).lstrip("-").isdigit()})


def set_role(tg_id: int, role: str, groups: list[int] | None, by: int) -> dict:
    if role not in ROLES:
        raise ValueError("Неизвестная роль")
    if int(tg_id) in config.settings.owners and role != "owner":
        raise ValueError("Владельца из настроек сервера понизить нельзя")
    db.exe("UPDATE users SET role=?, groups=? WHERE tg_id=?",
           (role, db.jdump(sorted({int(g) for g in (groups or [])})), int(tg_id)))
    db.audit(by, "role", {"user": tg_id, "role": role, "groups": groups})
    return get_user(tg_id)


def display_name(u: dict | None) -> str:
    if not u:
        return "кто-то"
    name = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x) or ""
    if u.get("username"):
        return f"{name} (@{u['username']})".strip() if name else f"@{u['username']}"
    return name or str(u.get("tg_id"))


def notify_enabled(u: dict | None) -> bool:
    """Personal digests and alerts in DM (private mode). Owners get them by default, others opt in."""
    if not u:
        return False
    pref = (u.get("prefs") or {}).get("notify")
    if pref is None:
        return u.get("role") == "owner" or int(u.get("tg_id") or 0) in config.settings.owners
    return bool(pref)


def set_notify(tg_id: int, on: bool) -> None:
    u = get_user(tg_id)
    if not u:
        return
    prefs = dict(u.get("prefs") or {})
    prefs["notify"] = bool(on)
    db.exe("UPDATE users SET prefs=? WHERE tg_id=?", (db.jdump(prefs), int(tg_id)))


def owners() -> list[dict]:
    return db.q("SELECT * FROM users WHERE role='owner'")


# ---------------------------------------------------------------- owner groups and invites

def owner_groups() -> set[int]:
    return {int(x) for x in (db.get_setting("owner_groups") or "").replace(" ", "").split(",") if x.lstrip("-").isdigit()}


def group_label(group_id, name: str) -> str:
    try:
        own = int(group_id or 0) in owner_groups()
    except (TypeError, ValueError):
        own = False
    return f"{name} (овнер)" if own else name


def create_invite(role: str, groups: list[int] | None, by: int, label: str = "") -> str:
    import secrets
    if role not in ROLES or role == "pending":
        raise ValueError("Неизвестная роль")
    token = secrets.token_urlsafe(9).replace("-", "x").replace("_", "y")
    db.exe("INSERT INTO invites(token, role, groups, label, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
           (token, role, db.jdump(sorted({int(g) for g in (groups or [])})), label[:60], by, db.now()))
    db.audit(by, "invite_created", {"role": role, "groups": groups, "label": label})
    return token


def use_invite(token: str, tg: dict) -> tuple[bool, str]:
    inv = db.one("SELECT * FROM invites WHERE token=?", (token,))
    if not inv or inv["revoked"]:
        return False, "Приглашение не найдено или отозвано. Попросите овнера прислать новое."
    user = touch_user(tg)
    if inv["used_by"] and int(inv["used_by"]) != user["tg_id"]:
        return False, "Это приглашение уже использовал другой человек. Попросите овнера прислать новое."
    groups = db.jload(inv["groups"], [])
    if user["tg_id"] not in config.settings.owners:
        set_role(user["tg_id"], inv["role"], groups, int(inv["created_by"] or 0))
    db.exe("UPDATE invites SET used_by=?, used_at=? WHERE token=?", (user["tg_id"], db.now(), token))
    db.audit(user["tg_id"], "invite_used", {"role": inv["role"], "label": inv["label"]})
    return True, ROLES[inv["role"]]


def invites() -> list[dict]:
    rows = db.q("SELECT * FROM invites WHERE revoked=0 ORDER BY created_at DESC LIMIT 30")
    for r in rows:
        r["groups"] = db.jload(r["groups"], [])
    return rows


# ---------------------------------------------------------------- Telegram Mini App initData

def validate_init_data(init_data: str, bot_token: str, max_age: int = 86400) -> dict | None:
    """Returns the parsed user dict if the signature is valid and fresh, else None."""
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    received = pairs.pop("hash", "")
    if not received:
        return None
    check = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received):
        return None
    try:
        if time.time() - int(pairs.get("auth_date", "0")) > max_age:
            return None
        user = json.loads(pairs.get("user", "{}"))
    except (TypeError, ValueError):
        return None
    if not user.get("id"):
        return None
    user["_start_param"] = pairs.get("start_param", "")
    return user


def sign_init_data(user: dict, bot_token: str, start_param: str = "", auth_date: int | None = None) -> str:
    """Build valid initData (tests and QA only)."""
    from urllib.parse import urlencode
    pairs = {"auth_date": str(auth_date or int(time.time())), "query_id": "AAtest",
             "user": json.dumps(user, separators=(",", ":"), ensure_ascii=False)}
    if start_param:
        pairs["start_param"] = start_param
    check = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)
