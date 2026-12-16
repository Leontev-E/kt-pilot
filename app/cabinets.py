"""Whose FBTool cabinets. Owner, 2026-10-16: launching is open to every member of the bot, each from the ad accounts
they took as their own in the shared FBTool login.

A cabinet belongs to one person. The bridge lets writes reach only the FBTool accounts somebody took a cabinet in, or
the autopilot runs a campaign in, on top of its own ALLOWED_ACCOUNTS - so what the team launches can be looked after
and nothing else in the login is touched.
"""
from __future__ import annotations

from . import access, bridge, config, db, providers


class CabinetError(Exception):
    pass


def owner_of(account, ad_account) -> dict | None:
    return db.one("SELECT * FROM fb_cabinets WHERE account=? AND ad_account=?", (str(account), str(ad_account)))


def _named(rows: list[dict]) -> list[dict]:
    for r in rows:
        r["owner_name"] = access.display_name(access.get_user(int(r["user_id"] or 0)) or {"tg_id": r["user_id"]})
    return rows


def mine(user_id: int) -> list[dict]:
    return _named(db.q("SELECT * FROM fb_cabinets WHERE user_id=? ORDER BY account, added_at", (int(user_id),)))


def everyone() -> list[dict]:
    return _named(db.q("SELECT * FROM fb_cabinets ORDER BY account, added_at"))


def may_launch(scope: access.Scope, account, ad_account) -> str:
    """"" when this person may launch into the cabinet, else why not. The owner may use anyone's cabinet."""
    cur = owner_of(account, ad_account)
    if not cur:
        return f"Кабинет {ad_account} не добавлен - добавьте его в «Мои кабинеты»"
    if int(cur["user_id"]) != int(scope.user_id) and not scope.all:
        return f"Кабинет {ad_account} - {_named([cur])[0]['owner_name']}, запускать в нём может только он сам"
    return ""


def claim(user_id: int, account, ad_account, name: str = "", account_name: str = "") -> dict:
    with db.transaction():
        cur = owner_of(account, ad_account)
        if cur and int(cur["user_id"]) != int(user_id):
            raise CabinetError(f"Кабинет {ad_account} уже у {_named([cur])[0]['owner_name']}")
        if cur:
            return cur
        is_bulka = providers.bulka_external_id(str(account)) is not None
        for row in db.q("SELECT account FROM fb_cabinets WHERE ad_account=? AND account<>?", (str(ad_account), str(account))):
            if (providers.bulka_external_id(row["account"]) is not None) != is_bulka:
                raise CabinetError("Этот кабинет уже закреплён через другую программу")
        db.exe("INSERT INTO fb_cabinets(account, ad_account, user_id, name, account_name, added_at) VALUES (?,?,?,?,?,?)",
               (str(account), str(ad_account), int(user_id), name[:120], account_name[:120], db.now()))
        db.audit(user_id, "fb_cabinet_added", {"account": str(account), "ad_account": str(ad_account), "name": name})
        return owner_of(account, ad_account)


def release(scope: access.Scope, account, ad_account) -> dict | None:
    cur = owner_of(account, ad_account)
    if not cur:
        return None
    if int(cur["user_id"]) != int(scope.user_id) and not scope.all:
        raise CabinetError("Это не ваш кабинет - убрать его может только он сам или овнер")
    db.exe("DELETE FROM fb_cabinets WHERE account=? AND ad_account=?", (str(account), str(ad_account)))
    db.audit(scope.user_id, "fb_cabinet_removed", {"account": str(account), "ad_account": str(ad_account),
                                                   "owner": cur["user_id"]})
    return cur


def accounts_in_use() -> list[str]:
    """Open to writes: a cabinet someone took there, or a campaign the autopilot runs there."""
    rows = db.q("SELECT account FROM fb_cabinets UNION SELECT account FROM fb_campaigns WHERE managed=1")
    return sorted({str(r["account"]) for r in providers.fbtool_accounts(rows, "account")
                   if str(r.get("account") or "").isdigit()})


def seed() -> int:
    """Once, on the first start with this table: the cabinets launched from so far are the owner's."""
    if db.one("SELECT 1 AS x FROM fb_cabinets LIMIT 1") or not config.settings.owners:
        return 0
    owner = sorted(config.settings.owners)[0]
    rows = db.q("SELECT DISTINCT account, ad_account FROM fb_campaigns WHERE account <> '' AND ad_account <> ''")
    for r in rows:
        db.exe("INSERT OR IGNORE INTO fb_cabinets(account, ad_account, user_id, name, account_name, added_at) "
               "VALUES (?,?,?,?,?,?)", (str(r["account"]), str(r["ad_account"]), owner, "", "", db.now()))
    return len(rows)


async def sync() -> dict:
    """Hand the bridge the accounts that are in use now; it never narrows its own ALLOWED_ACCOUNTS."""
    return await bridge.set_granted(accounts_in_use(), caller="kt-pilot:cabinets")
