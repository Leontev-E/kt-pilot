"""Provider identities for the profiles shared by reports, cabinet grants and campaign history."""
from __future__ import annotations

from . import config, db

BULKA_PREFIX = "bulka:"


def bulka_enabled() -> bool:
    return bool(config.settings.bulka_api_key)


def default_provider() -> str:
    if bulka_enabled() and db.get_setting("fb_default_provider", "fbtool") == "bulka":
        return "bulka"
    return "fbtool"


def bulka_account_id(external_id: str) -> str:
    binding = db.one("SELECT account FROM fb_bulka_bindings WHERE external_id=?", (external_id,))
    return binding["account"] if binding else BULKA_PREFIX + external_id


def bulka_external_id(account: str) -> str | None:
    if account.startswith(BULKA_PREFIX):
        return account[len(BULKA_PREFIX):] or None
    binding = db.one("SELECT external_id FROM fb_bulka_bindings WHERE account=?", (account,))
    return binding["external_id"] if binding else None


def fbtool_accounts(rows: list[dict], key: str = "id") -> list[dict]:
    migrated = {row["account"] for row in db.q("SELECT account FROM fb_bulka_bindings")}
    return [row for row in rows
            if str(row.get(key) or "") not in migrated and not str(row.get(key) or "").startswith(BULKA_PREFIX)]
