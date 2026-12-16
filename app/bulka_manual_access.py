"""Verify an operator's FB Tool manifest and share exactly one existing cabinet grant with manual Bulka launches."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys

from . import bulka, config, db, providers


class Blocked(ValueError):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Blocked("Проверьте параметры команды. Справка доступна с --help.")


def _numeric(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,30}", value):
        raise Blocked("В манифесте или каталоге отсутствует корректный числовой ID.")
    return value


def _ids(values):
    if not isinstance(values, list) or not values:
        raise Blocked("Ожидался полный непустой список ID кабинетов.")
    items = tuple(sorted(_numeric(v) for v in values))
    if len(set(items)) != len(items):
        raise Blocked("В списке кабинетов повторяется ID.")
    return items


def _unique_fields(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise Blocked("В JSON-манифесте повторяется поле.")
        obj[key] = value
    return obj


@dataclass(frozen=True)
class Source:
    legacy: str
    meta: str
    expected: tuple[str, ...]
    claimed: tuple[str, ...]
    cabinet: str

    @classmethod
    def from_manifest(cls, raw, cabinet=None):
        allowed = {"source", "source_profile_id", "meta_profile_id", "source_cabinets", "claimed_in_kt_pilot",
                   "name", "source_group", "source_proxy_id", "destination_proxy_id", "destination_proxy_protocol",
                   "managed_campaigns_in_kt_pilot", "source_profile_controls"}
        if not isinstance(raw, dict) or raw.keys() - allowed or raw.get("source") != "FB Tool":
            raise Blocked("Нужен безопасный манифест источника FB Tool с ID профиля и кабинетов.")
        controls = raw.get("source_profile_controls", {})
        if (not isinstance(controls, dict) or controls.keys() - {"comments_status", "tg_ntf", "billings_ntf",
                "moderation_ntf", "status_ntf", "autopublish_fp"} or any(type(v) is not bool for v in controls.values())):
            raise Blocked("В дополнительных полях манифеста обнаружены неподдерживаемые настройки.")
        expected, claimed = _ids(raw.get("source_cabinets")), _ids(raw.get("claimed_in_kt_pilot"))
        if not set(claimed) <= set(expected):
            raise Blocked("Закреплённый в KT кабинет отсутствует в списке кабинетов FB Tool.")
        if cabinet is None:
            if len(claimed) != 1:
                raise Blocked("Укажите один из закреплённых кабинетов параметром --cabinet.")
            cabinet = claimed[0]
        if _numeric(cabinet) not in claimed:
            raise Blocked("Выбранный кабинет не указан среди исходных закреплений KT.")
        return cls(_numeric(raw.get("source_profile_id")), _numeric(raw.get("meta_profile_id")), expected, claimed, cabinet)


def _matched_profile(profiles, meta, external=None):
    if external is not None:
        requested = [p for p in profiles if p.get("id") == external]
        if not requested:
            raise Blocked("Указанный профиль Булки отсутствует или недоступен.")
        if len(requested) != 1 or requested[0].get("account_id") != meta:
            raise Blocked("Булка не подтвердила исходный Meta ID для указанного профиля.")
    matches = [p for p in profiles if p.get("account_id") == meta]
    if not matches:
        raise Blocked("Булка не вернула доступный профиль с исходным Meta ID.")
    if len(matches) != 1:
        raise Blocked("В Булке несколько профилей с исходным Meta ID.")
    found = matches[0].get("id")
    if not isinstance(found, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", found):
        raise Blocked("Булка вернула непригодный для KT идентификатор профиля.")
    if external is not None and found != external:
        raise Blocked("Meta ID и указанный профиль Булки не совпали.")
    if sum(p.get("id") == found for p in profiles) != 1:
        raise Blocked("Идентификатор профиля в каталоге Булки неоднозначен.")
    return found


def _inventory(cabinets, expected):
    reported = []
    for row in cabinets:
        account_id = _numeric(row.get("account_id"))
        if row.get("id") not in {account_id, "act_" + account_id}:
            raise Blocked("Булка вернула противоречивые ID рекламного кабинета.")
        reported.append(account_id)
    if len(reported) != len(set(reported)):
        raise Blocked("Булка повторила ID кабинета.")
    missing, extra = set(expected) - set(reported), set(reported) - set(expected)
    if missing or extra:
        parts = []
        if missing:
            parts.append("отсутствуют " + ", ".join(sorted(missing)))
        if extra:
            parts.append("дополнительно получены " + ", ".join(sorted(extra)))
        raise Blocked("Список кабинетов Булки отличается от манифеста FB Tool. " + ". ".join(parts) + ".")


def _open_db(mode):
    uri = Path(config.settings.db_path).resolve().as_uri() + "?mode=" + mode
    conn = sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)
    conn.row_factory = sqlite3.Row
    if mode == "ro":
        conn.execute("PRAGMA query_only=ON")
    return conn


def _table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _inspect_local(conn, source: Source, external):
    if not conn.execute("SELECT 1 FROM fb_accounts WHERE id=?", (source.legacy,)).fetchone():
        raise Blocked("Исходный профиль не найден в базе KT Pilot.")
    rows = conn.execute("SELECT ad_account,user_id,added_at FROM fb_cabinets WHERE account=?", (source.legacy,)).fetchall()
    if {r["ad_account"] for r in rows} != set(source.claimed):
        raise Blocked("Текущие закрепления профиля в KT расходятся с манифестом.")
    grant = next(r for r in rows if r["ad_account"] == source.cabinet)
    owners = conn.execute("SELECT account,user_id FROM fb_cabinets WHERE ad_account=?", (source.cabinet,)).fetchall()
    if not grant["user_id"] or {r["user_id"] for r in owners} != {grant["user_id"]}:
        raise Blocked("Для выбранного кабинета нет единственного действующего владельца в KT.")
    if any(not isinstance(r["account"], str) or r["account"].startswith(providers.BULKA_PREFIX) for r in owners):
        raise Blocked("У выбранного кабинета уже есть отдельное закрепление через Булку.")
    if _table(conn, "fb_bulka_bindings") and conn.execute(
            "SELECT 1 FROM fb_bulka_bindings WHERE account=? OR external_id=? OR meta_profile_id=?",
            (source.legacy, external, source.meta)).fetchone():
        raise Blocked("Найдена полная привязка поставщика. Ручная связь для этого профиля недоступна.")
    existing = False
    if _table(conn, "fb_bulka_manual_cabinets"):
        links = conn.execute("""SELECT * FROM fb_bulka_manual_cabinets WHERE external_id=? OR legacy_account=?
                                OR meta_profile_id=? OR cabinet=?""",
                             (external, source.legacy, source.meta, source.cabinet)).fetchall()
        for row in links:
            if (row["external_id"], row["legacy_account"], row["meta_profile_id"], row["expected_cabinets"]) != (
                    external, source.legacy, source.meta, db.jdump(list(source.expected))):
                raise Blocked("Существующая ручная связь указывает другой профиль или набор кабинетов.")
            existing |= row["cabinet"] == source.cabinet
    draft = [config.settings.team_name, source.legacy, source.meta, external, source.cabinet,
             list(source.expected), list(source.claimed), grant["user_id"], grant["added_at"]]
    digest = hashlib.sha256(db.jdump(draft).encode("utf-8")).hexdigest()
    return digest, existing


async def preflight(source: Source, external=None):
    if not providers.bulka_enabled():
        raise Blocked("Булка не подключена в этом экземпляре KT Pilot.")
    profiles = await bulka.accounts()
    external = _matched_profile(profiles, source.meta, external)
    _inventory(await bulka.ad_accounts(external), source.expected)
    with closing(_open_db("ro")) as conn:
        conn.execute("BEGIN")
        digest, existing = _inspect_local(conn, source, external)
    return {"external_id": external, "meta_profile_id": source.meta, "legacy_account": source.legacy,
            "cabinet": source.cabinet, "expected_cabinets": list(source.expected), "receipt": digest, "linked": existing}


async def link(source: Source, receipt: str, external=None):
    if not isinstance(receipt, str) or not re.fullmatch(r"[a-f0-9]{64}", receipt):
        raise Blocked("Нужна квитанция успешно завершённого preflight.")
    checked = await preflight(source, external)
    if checked["receipt"] != receipt:
        raise Blocked("Квитанция не соответствует текущим данным. Повторите preflight.")
    with closing(_open_db("rw")) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if not _table(conn, "fb_bulka_manual_cabinets"):
                raise Blocked("Таблица ручных связей ещё не установлена в KT Pilot.")
            digest, existing = _inspect_local(conn, source, checked["external_id"])
            if digest != receipt:
                raise Blocked("За время проверки закрепление изменилось. Повторите preflight.")
            if not existing:
                conn.execute("""INSERT INTO fb_bulka_manual_cabinets(external_id,cabinet,legacy_account,meta_profile_id,expected_cabinets)
                                VALUES (?,?,?,?,?)""", (checked["external_id"], source.cabinet, source.legacy,
                                                         source.meta, db.jdump(list(source.expected))))
    return {**checked, "linked": True, "created": not existing}


def aliases(external):
    # A full cutover keeps its existing authority. Manual rows never participate in provider routing.
    if providers.bulka_account_id(external) != providers.BULKA_PREFIX + external:
        return {}
    rows = db.q("""SELECT m.*, EXISTS(SELECT 1 FROM fb_bulka_bindings b WHERE b.account=m.legacy_account
                                     OR b.meta_profile_id=m.meta_profile_id) AS other_full_binding
                   FROM fb_bulka_manual_cabinets m WHERE m.external_id=?""", (external,))
    return {row["cabinet"]: row for row in rows}


def source_manages_claim(cabinet):
    return db.one("""SELECT 1 FROM fb_bulka_manual_cabinets m WHERE m.cabinet=? AND NOT EXISTS
                     (SELECT 1 FROM fb_bulka_bindings b WHERE b.external_id=m.external_id
                      OR b.account=m.legacy_account OR b.meta_profile_id=m.meta_profile_id)""", (cabinet,)) is not None


def authority(row, claims):
    if row["other_full_binding"]:
        return None
    owner = claims.get(row["legacy_account"])
    return owner if owner and set(claims.values()) == {owner} else None


def snapshot(links, targets):
    return {i: [links[i]["legacy_account"], links[i]["meta_profile_id"], links[i]["expected_cabinets"]]
            for i in targets if i in links}


async def verify_live(external, links, cabinets, *, profiles=None):
    identities = {(r["meta_profile_id"], r["expected_cabinets"]) for r in links.values()}
    if len(identities) != 1 or any(r["other_full_binding"] for r in links.values()):
        raise Blocked("Изменился исходный профиль ручной связи. Нужна повторная сверка.")
    meta, expected = identities.pop()
    live_profiles = profiles if profiles is not None else await bulka.accounts()
    _matched_profile(live_profiles, meta, external)
    _inventory(cabinets, _ids(db.jload(expected, None)))


def main(argv=None):
    parser = _Parser(description="Сверка и подключение ручного доступа к одному закреплённому кабинету.")
    parser.add_argument("action", choices=("preflight", "link"))
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--cabinet")
    parser.add_argument("--external-id")
    parser.add_argument("--receipt")
    try:
        args = parser.parse_args(argv)
        if str(args.manifest) == "-":
            content = sys.stdin.read(131073).removeprefix("\ufeff")
        else:
            with args.manifest.open("r", encoding="utf-8-sig") as file:
                content = file.read(131073)
        if len(content) > 131072:
            raise Blocked("Манифест слишком велик.")
        source = Source.from_manifest(json.loads(content, object_pairs_hook=_unique_fields), args.cabinet)
        if args.action == "link":
            result = asyncio.run(link(source, args.receipt, args.external_id))
        else:
            if args.receipt:
                raise Blocked("Для preflight квитанция не нужна.")
            result = asyncio.run(preflight(source, args.external_id))
    except (OSError, sqlite3.Error):
        reason = "Манифест или рабочая база KT Pilot недоступны."
    except (UnicodeError, json.JSONDecodeError):
        reason = "Манифест не является корректным JSON."
    except (Blocked, bulka.BulkaError) as error:
        reason = str(error)
    else:
        verdict = "ВЕРДИКТ: OK " + ("Ручная связь сохранена." if args.action == "link" else "Профиль и кабинеты сверены.")
        print(verdict)
        print("NEXT: " + ("Проверить кабинет в мини-аппе." if args.action == "link" else "Для сохранения укажите link и --receipt из результата."))
        print(json.dumps(result, ensure_ascii=False))
        print(verdict)
        return 0
    verdict = "ВЕРДИКТ: BLOCKED " + reason
    print(verdict)
    print("NEXT: Уточнить расхождение и повторить preflight.")
    print(verdict)
    return 2


if __name__ == "__main__":
    sys.exit(main())
