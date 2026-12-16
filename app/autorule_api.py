"""Scoped FBTool autorule inventory and dry-run planning for the Mini App."""
from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from . import autopilot, bridge, cabinets, db, policy, providers, rule_presets, writes
from .api import Who, who

router = APIRouter(prefix="/api/fb/autorules", tags=["autorules"])
ID_PATTERN = r"^[0-9]{1,30}$"
Id = Annotated[str, StringConstraints(pattern=ID_PATTERN)]
Pair = tuple[str, str]
MAX_TARGETS = 50
CACHE_TTL = 300
RECHECK_TTL = 30
PROFILE_ERRORS = {"oauth", "profile_fence", "need_session", "not_configured"}
READ_ONLY_REASON = "FBTool: доступны только просмотр и предпросмотр автоправил."
UNKNOWN_RULES = "Внешние правила неизвестны"
TEMPLATE_KEYS = ("id", "name", "group_id", "group_name", "evaluation_type", "conditions_summary", "action_summary")
EDITOR_KEYS = ("name", "evaluation_type", "schedule_type", "start_minute", "time_preset", "entity_type",
               "effective_status", "execution_type", "budget_action", "amount", "limit", "action_frequency",
               "group", "groupName", "no_conditions", "conditions", "trigger")
ACTION_FAMILY = {"PAUSE": "status", "UNPAUSE": "status", "CHANGE_BUDGET": "budget", "CHANGE_BUDGET_DAY": "budget"}
ACTION_LABELS = {"приостановить": "PAUSE", "выключить": "PAUSE", "возобновить": "UNPAUSE", "включить": "UNPAUSE",
                 "изменить бюджет": "CHANGE_BUDGET", "изменить дневной бюджет": "CHANGE_BUDGET_DAY"}
ERRORS = {
    "oauth": "FBTool вернул ошибку OAuth для профиля.",
    "profile_fence": "Профиль не разрешён текущими настройками моста FBTool.",
    "cabinet_not_found": "FBTool не подтвердил кабинет в этом профиле.",
    "template_not_found": "Шаблон не найден в FBTool.",
    "need_session": "Сессия FBTool истекла. Требуется вход.",
    "not_configured": "FBTool-мост не подключён.",
    "unavailable": "FBTool-мост не ответил вовремя или недоступен.",
    "operation_rejected": "FBTool не смог построить предпросмотр. Проверьте шаблон, кабинет и параметры.",
    "already_attached": "В одном из кабинетов уже есть правило из выбранного набора.",
    "invalid_response": "FBTool-мост вернул неполные или несовпадающие данные.",
    "bridge_error": "Не удалось получить данные от FBTool-моста.",
}


class BridgeFailure(Exception):
    def __init__(self, code: str):
        self.error = {"code": code, "message": ERRORS[code]}
        super().__init__(ERRORS[code])


def ensure_autorule_cache_tables() -> None:
    db.exe("""CREATE TABLE IF NOT EXISTS fb_autorule_cache (
        kind TEXT NOT NULL, account TEXT NOT NULL, object_id TEXT NOT NULL,
        payload TEXT NOT NULL, synced_at TEXT, stored_at REAL NOT NULL,
        PRIMARY KEY(kind, account, object_id))""")
    db.exe("""CREATE TABLE IF NOT EXISTS fb_autorule_mappings (
        owner_id INTEGER NOT NULL, account TEXT NOT NULL, ad_account_id TEXT NOT NULL,
        local_preset_version TEXT NOT NULL, template_id TEXT NOT NULL, instance_id TEXT NOT NULL,
        synced_at TEXT NOT NULL,
        PRIMARY KEY(owner_id, account, ad_account_id, local_preset_version, template_id, instance_id))""")


def _is_id(value) -> bool:
    return isinstance(value, str) and re.fullmatch(ID_PATTERN, value) is not None


def _synced(value):
    if isinstance(value, str):
        try:
            if datetime.fromisoformat(value).tzinfo is not None:
                return value
        except ValueError:
            pass
    raise BridgeFailure("invalid_response")


def _upstream_error(status: int, body: dict, *, preview: bool) -> str:
    error = body.get("error")
    if isinstance(error, dict) and (str(error.get("code")) == "2500" or error.get("type") == "OAuthException"):
        return "oauth"
    detail = str(body.get("detail") or error or body.get("message") or "").casefold()
    if "oauth" in detail:
        return "oauth"
    if status == 409 or body.get("need_session") is True:
        return "need_session"
    if body.get("fence_warnings") or "не разрешён для изменений" in detail or status == 403:
        return "profile_fence"
    if "уже есть правило из выбранного набора" in detail:
        return "already_attached"
    if detail.startswith("кабинет ") and "не найден однозначно" in detail:
        return "cabinet_not_found"
    if detail.startswith("шаблон ") and "не найден" in detail:
        return "template_not_found"
    if preview and (status in (400, 422) or body.get("ok") is False):
        return "operation_rejected"
    return "bridge_error"


async def _bridge_read(kind: str, account: str, item: str, refresh: bool) -> dict:
    params = {"refresh": "true"} if refresh else {}
    if kind == "catalog":
        path = "/autorules"
    elif kind == "template" and _is_id(item):
        path = f"/autorules/{item}"
    elif kind == "cabinet" and _is_id(account) and _is_id(item):
        path = "/autorules/cabinet"
        params.update(account=account, ad_account_id=item)
    else:
        raise BridgeFailure("invalid_response")
    return await _request("GET", path, params=params)


async def _request(method: Literal["GET", "POST"], path: str, **kwargs) -> dict:
    if not bridge.enabled():
        raise BridgeFailure("not_configured")
    if not ((method == "GET" and (path in ("/autorules", "/autorules/cabinet") or
                                  (path.startswith("/autorules/") and _is_id(path.removeprefix("/autorules/"))))) or
            (method == "POST" and path == "/autorules/preview" and kwargs.get("json", {}).get("dry_run") is True)):
        raise BridgeFailure("invalid_response")
    # The shared client supplies bridge auth. This one POST is a dry-run, even when global writes are disabled.
    try:
        async with asyncio.timeout(15):
            response = await bridge.client().request(method, path, follow_redirects=False, **kwargs)
    except (TimeoutError, httpx.HTTPError):
        raise BridgeFailure("unavailable") from None
    try:
        body = response.json()
    except ValueError:
        body = None
    if response.is_error or response.is_redirect:
        raise BridgeFailure(_upstream_error(response.status_code, body if isinstance(body, dict) else {},
                                            preview=method == "POST"))
    if not isinstance(body, dict):
        raise BridgeFailure("invalid_response")
    if body.get("error") or body.get("success") is False or body.get("ok") is False:
        raise BridgeFailure(_upstream_error(response.status_code, body, preview=method == "POST"))
    return body


def _items(value):
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise BridgeFailure("invalid_response")
    return value


def _text(value) -> str | None:
    return value if isinstance(value, str) else None


def _template_row(row: dict) -> dict:
    if not _is_id(row.get("id")):
        raise BridgeFailure("invalid_response")
    return {key: _text(row.get(key)) for key in TEMPLATE_KEYS}


def _editor(row: dict) -> dict:
    values = {key: _text(row.get(key)) for key in EDITOR_KEYS}
    for key in ("start_minute", "action_frequency"):
        value = row.get(key)
        values[key] = int(value) if _is_id(value) or type(value) is int else None
    values["no_conditions"] = row.get("no_conditions") is True
    for key in ("conditions", "trigger"):
        value = row.get(key)
        if key == "conditions":
            values[key] = [_condition(item) for item in _items(value if value is not None else [])]
        else:
            values[key] = _condition(value) if isinstance(value, dict) else None
    return values


def _condition(row: dict) -> dict:
    return {key: str(value) if type(value := row.get(key)) in (str, int, float) else None
            for key in ("field", "operator", "value")}


def _project(kind: str, account: str, item: str, body: dict) -> dict:
    stamp = _synced(body.get("synced_at"))
    if kind == "catalog":
        groups = _items(body.get("groups"))
        if any(not _is_id(row.get("id")) for row in groups):
            raise BridgeFailure("invalid_response")
        return {"synced_at": stamp, "groups": [{"id": row["id"], "name": _text(row.get("name"))} for row in groups],
                "templates": [_template_row(row) for row in _items(body.get("templates"))]}
    if kind == "template":
        if item != body.get("id") or not isinstance(body.get("details"), dict):
            raise BridgeFailure("invalid_response")
        return {"synced_at": stamp, "template": _template_row(body), "details": _editor(body["details"])}
    if (body.get("account"), body.get("ad_account_id")) != (account, item) or type(body.get("stale")) is not bool:
        raise BridgeFailure("invalid_response")
    rules = _items(body.get("attached_rules"))
    ids = [row.get("id") for row in rules]
    # The bridge does not distinguish a complete empty inventory from a page without attachment controls.
    confirmed = bool(rules and not body["stale"] and all(map(_is_id, ids)) and len(set(ids)) == len(ids))
    return {"synced_at": stamp, "identity_status": "confirmed" if confirmed else "unknown",
            "attached_instances": [{"id": row["id"], "name": _text(row.get("name")),
                                    "summary": _text(row.get("summary"))} for row in rules] if confirmed else []}


async def _snapshot(kind: str, account: str = "", item: str = "", *, refresh=False, reload=False) -> dict:
    key = kind, account, item
    if not refresh and not reload:
        row = db.one("SELECT payload, stored_at FROM fb_autorule_cache WHERE kind=? AND account=? AND object_id=?", key)
        if row:
            payload = db.jload(row["payload"], {})
            ttl = RECHECK_TTL if payload.get("error") or payload.get("identity_status") == "unknown" else CACHE_TTL
            if payload and 0 <= time.time() - row["stored_at"] < ttl:
                return payload
    try:
        payload = _project(kind, account, item, await _bridge_read(kind, account, item, refresh))
    except BridgeFailure as exc:
        payload = {"error": exc.error, "synced_at": None}
    db.exe("""INSERT INTO fb_autorule_cache VALUES (?,?,?,?,?,?) ON CONFLICT(kind, account, object_id)
              DO UPDATE SET payload=excluded.payload, synced_at=excluded.synced_at, stored_at=excluded.stored_at""",
           (*key, db.jdump(payload), payload["synced_at"], time.time()))
    return payload


def _allowed(w: Who) -> dict[Pair, dict]:
    rows = cabinets.everyone() if w.scope.all else cabinets.mine(w.scope.user_id)
    return {(row["account"], row["ad_account"]): row for row in providers.fbtool_accounts(rows, "account")}


def _allowed_pair(allowed: dict[Pair, dict], account: str | None, aid: str) -> Pair:
    if account is not None and (account, aid) in allowed:
        return account, aid
    if account is None:
        possible = [key for key in allowed if key[1] == aid]
        if len(possible) == 1:
            return possible[0]
        if possible:
            raise HTTPException(409, "Укажите профиль FBTool: кабинет есть в нескольких ваших профилях.")
    raise HTTPException(403, "Кабинет недоступен в вашем профиле FBTool.")


def _mappings(w: Who, cabinet: dict, template_id: str | None = None) -> list[dict]:
    rows = db.q("""SELECT owner_id, account, ad_account_id, local_preset_version, template_id, instance_id, synced_at
                 FROM fb_autorule_mappings WHERE owner_id=? AND account=? AND ad_account_id=?
                 AND (? IS NULL OR template_id=?) ORDER BY local_preset_version, template_id, instance_id""",
                (cabinet["user_id"], cabinet["account"], cabinet["ad_account"], template_id, template_id))
    return [row for row in rows if _version_visible(w, row["local_preset_version"])]


def _version_visible(w: Who, version_id: str) -> bool:
    try:
        rule_presets.version_for(w.scope.user_id, version_id)
    except rule_presets.PolicyError:
        return False
    return True


def _action(details: dict, operation: str, *, template_id=None, instance_id=None) -> dict:
    return {"operation": operation, "template_id": template_id, "instance_id": instance_id, "name": details.get("name"),
            "action": details.get("execution_type"), "scope": details.get("entity_type"), "timezone": None,
            "status": details.get("effective_status"), "details": details}


def _instance_action(row: dict, operation: str) -> dict:
    summary = (row.get("summary") or "").strip()
    action = summary if summary in (*ACTION_FAMILY, "CHANGE_BID") else ACTION_LABELS.get(summary.casefold())
    return {**_action({"name": row.get("name"), "execution_type": action}, operation, instance_id=row["id"]),
            "details": None, "summary": row.get("summary")}


STATUS_RULES = ("stop_no_results", "stop_cpl", "day_stop", "no_approve", "resume", "copies_failed", "roi_hold", "roi_resume")


def _local_state(w: Who, pair: Pair) -> tuple[list[dict], set[str]]:
    rows = db.q("""SELECT * FROM fb_campaigns WHERE account=? AND ad_account=? AND deleted_at IS NULL
                 ORDER BY campaign_id""", pair)
    engine_on = autopilot.enabled() and writes.allowed()
    assignments, families = [], set()
    for row in rows:
        cid = row["campaign_id"]
        binding = policy.binding(cid)
        visible = w.scope.all or (rule_presets.can_manage(w.scope.user_id, cid) if w.scope.role == "buyer" else
                                  w.scope.allows_group(rule_presets.campaign_context(row).get("group_id")))
        if binding and visible and _version_visible(w, binding["version_id"]):
            assignments.append({"campaign_id": cid, "preset_id": binding["preset_id"], "name": binding["name"],
                                "local_preset_version": binding["version_id"], "version_number": binding["number"],
                                "mode": binding["mode"], "managed": bool(row["managed"])})
        if not engine_on or not row["managed"] or policy.observing(cid):
            continue
        if not binding or binding["legacy"]:
            families.add("status")
            continue
        cfg = policy.config_to_rules(binding["config"])
        keys = [key for key in STATUS_RULES if not (key == "day_stop" and not cfg["day_spend_no_leads"])
                and not (key in ("roi_hold", "roi_resume") and not cfg["profit_hold_enabled"])]
        if any(policy.mode(cid, key) in ("auto", "confirm") for key in keys):
            families.add("status")
        if cfg["auto_duplication"] and policy.mode(cid, "copy") in ("auto", "confirm"):
            families.add("budget")
    return assignments, families


def _conflicts(pair: Pair, actions: list[dict], local_families: set[str]) -> list[dict]:
    return [{"account": pair[0], "ad_account_id": pair[1], "template_id": action.get("template_id"),
             "instance_id": action.get("instance_id"), "external_action": action["action"], "action_family": family,
             "severity": "potential", "message": "FBTool и автопилот KT Pilot могут менять статус в одном кабинете."
             if family == "status" else "FBTool и автопилот KT Pilot могут менять бюджет в одном кабинете."}
            for action in actions if (family := ACTION_FAMILY.get(action.get("action"))) in local_families]


def _cabinet_view(w: Who, pair: Pair, cabinet: dict, snapshot: dict) -> dict:
    error = snapshot.get("error")
    instances = snapshot.get("attached_instances", [])
    identity = "error" if error else snapshot["identity_status"]
    actions = [_instance_action(row, "attached") for row in instances]
    assignments, local_families = _local_state(w, pair)
    mappings = _mappings(w, cabinet)
    return {"ok": error is None, "read_only": True, "account": pair[0], "ad_account_id": pair[1],
            "name": cabinet["name"], "account_name": cabinet["account_name"], "identity_status": identity,
            "external_rules_label": "Прикреплённые правила FBTool" if identity == "confirmed" else UNKNOWN_RULES,
            "attached_instances": instances, "effective_rules": actions,
            "local_preset": {"assignments": assignments, "mappings": mappings} if assignments or mappings else None,
            "conflicts": _conflicts(pair, actions, local_families), "error": error, "synced_at": snapshot["synced_at"]}


@router.get("/overview")
async def overview(refresh: bool = False, w: Who = Depends(who)):
    ensure_autorule_cache_tables()
    allowed = _allowed(w)
    profiles: dict[str, list[Pair]] = {}
    for pair in allowed:
        profiles.setdefault(pair[0], []).append(pair)
    semaphore = asyncio.Semaphore(4)

    async def scan(pairs: list[Pair]) -> list[dict]:
        snapshots = []
        async with semaphore:
            profile_failure = None
            for index, pair in enumerate(pairs):
                snapshot = profile_failure or await _snapshot("cabinet", *pair, refresh=refresh and index == 0, reload=refresh)
                if snapshot.get("error", {}).get("code") in PROFILE_ERRORS:
                    profile_failure = snapshot
                snapshots.append(snapshot)
        return [_cabinet_view(w, pair, allowed[pair], profile_failure or snapshot)
                for pair, snapshot in zip(pairs, snapshots, strict=True)]

    catalog, *scans = await asyncio.gather(_snapshot("catalog", refresh=refresh) if allowed else asyncio.sleep(0, result={}),
                                           *(scan(pairs) for pairs in profiles.values()))
    views = [view for group in scans for view in group]
    errors = {(view["account"], view["error"]["code"]): view["error"] for view in views if view["error"]}
    if error := catalog.get("error"):
        errors[(None, error["code"])] = error
    stamps = [stamp for view in [catalog, *views] if (stamp := view.get("synced_at"))]
    local = []
    for preset in rule_presets.list_presets(w.scope.user_id):
        version = preset["latest_version"] or {}
        local.append({"preset_id": preset["id"], "owner_id": preset["owner_id"], "name": preset["name"],
                      "local_preset_version": version.get("id"), "version_number": version.get("number"),
                      "archived_at": preset["archived_at"]})
    return {"ok": not errors, "read_only": True, "write_disabled_reason": READ_ONLY_REASON,
            "templates": catalog.get("templates", []), "groups": catalog.get("groups", []), "cabinets": views,
            "local_presets": local, "conflicts": [conflict for view in views for conflict in view["conflicts"]],
            "profile_errors": [{"account": account, "error": error} for (account, _), error in errors.items()],
            "synced_at": min(stamps, key=datetime.fromisoformat) if stamps else None}


@router.get("/template/{template_id}")
async def template_detail(template_id: Annotated[str, Path(pattern=ID_PATTERN)], w: Who = Depends(who)):
    allowed = _allowed(w)
    if not allowed:
        raise HTTPException(403, "Нет доступных кабинетов FBTool.")
    ensure_autorule_cache_tables()
    snapshot = await _snapshot("template", item=template_id)
    if error := snapshot.get("error"):
        code = {"template_not_found": 404, "need_session": 409}.get(error["code"], 502)
        raise HTTPException(code, {"message": error["message"], "code": error["code"]})
    details = snapshot["details"]
    action = _action(details, "template", template_id=template_id)
    return {"ok": True, "read_only": True, "template": snapshot["template"], "details": details,
            "effective_rules": [action], "scope": action["scope"], "timezone": action["timezone"], "status": action["status"],
            "mappings": [mapping for cabinet in allowed.values() for mapping in _mappings(w, cabinet, template_id)],
            "synced_at": snapshot["synced_at"]}


@router.get("/cabinet")
async def cabinet(ad_account_id: Annotated[str, Query(pattern=r"^(act_)?[0-9]{1,30}$")],
                  account: Annotated[str | None, Query(pattern=ID_PATTERN)] = None, w: Who = Depends(who)):
    allowed = _allowed(w)
    pair = _allowed_pair(allowed, account, ad_account_id.removeprefix("act_"))
    ensure_autorule_cache_tables()
    return _cabinet_view(w, pair, allowed[pair], await _snapshot("cabinet", *pair))


class PreviewTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", coerce_numbers_to_str=True)

    account: Id
    ad_accounts: list[Id] = Field(min_length=1, max_length=MAX_TARGETS)


class PreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", coerce_numbers_to_str=True)

    action: Literal["attach", "detach", "create", "edit"]
    account: Id | None = None
    ad_accounts: list[Id] = Field(default_factory=list, max_length=MAX_TARGETS)
    targets: list[PreviewTarget] = Field(default_factory=list, max_length=MAX_TARGETS)
    type: Literal["rule", "group"] | None = None
    rule: Id | None = None
    rule_group: Id | None = None
    ad_account_id: Id | None = None
    rule_ids: list[Id] = Field(default_factory=list, max_length=MAX_TARGETS)
    template_id: Id | None = None
    fields: dict | None = None
    dry_run: Literal[True] = True


def _required_shape(body: dict, required: set[str]) -> None:
    keys = set(body) - {"action", "dry_run"}
    if keys != required:
        raise HTTPException(422, "Параметры не соответствуют выбранному виду предпросмотра.")


def _preview_targets(request: PreviewInput) -> tuple[dict, list[Pair]]:
    body = request.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
    body["dry_run"] = True
    if request.action == "attach":
        selector = {"rule"} if request.type == "rule" else {"rule_group"}
        destinations = {"targets"} if request.targets else {"account", "ad_accounts"}
        _required_shape(body, {"type"} | selector | destinations)
        groups = request.targets or [PreviewTarget(account=request.account, ad_accounts=request.ad_accounts)]
        pairs = [(group.account, aid) for group in groups for aid in group.ad_accounts]
        if len(pairs) > MAX_TARGETS or len(pairs) != len(set(pairs)):
            raise HTTPException(422, "Допустимо до 50 уникальных пар профиль / кабинет.")
    elif request.action == "detach":
        _required_shape(body, {"account", "ad_account_id", "rule_ids"})
        if len(request.rule_ids) != len(set(request.rule_ids)):
            raise HTTPException(422, "Идентификаторы экземпляров правил не должны повторяться.")
        pairs = [(request.account, request.ad_account_id)]
    else:
        fields = {"account", "fields"} | ({"template_id"} if request.action == "edit" else set())
        _required_shape(body, fields)
        pairs = []
    return body, pairs


def _verify_preview(plan: dict, request: PreviewInput, pairs: list[Pair]) -> None:
    if plan.get("action") != request.action:
        raise BridgeFailure("invalid_response")
    targets = _items(plan.get("targets"))
    if not pairs:
        if targets != [{"account": request.account, "template_id": request.template_id}]:
            raise BridgeFailure("invalid_response")
        return
    reported = []
    for target in targets:
        ids = target.get("ad_account_ids")
        if not _is_id(target.get("account")) or not isinstance(ids, list) or not all(map(_is_id, ids)):
            raise BridgeFailure("invalid_response")
        reported.extend((target["account"], aid) for aid in ids)
    if sorted(reported) != sorted(pairs):
        raise BridgeFailure("invalid_response")
    if request.action == "detach" and (len(targets) != 1 or targets[0].get("rule_ids") != request.rule_ids):
        raise BridgeFailure("invalid_response")


async def _preview_actions(request: PreviewInput, plan: dict, pairs: list[Pair], warnings: list[str]) -> list[dict]:
    if request.action == "detach":
        snapshot = await _snapshot("cabinet", *pairs[0])
        instances = {row["id"]: row for row in snapshot.get("attached_instances", [])}
        if not all(instance in instances for instance in request.rule_ids):
            warnings.append("Мост подтвердил идентификаторы для предпросмотра, но сведения о части правил недоступны.")
        return [_instance_action(instances.get(instance, {"id": instance}), "detach") for instance in request.rule_ids]
    if request.action in ("create", "edit"):
        planned = _items(plan.get("requests"))
        if len(planned) != 1 or not isinstance(form := planned[0].get("form"), dict) or not form.get("execution_type"):
            raise BridgeFailure("invalid_response")
        details = _editor({**form, "conditions": request.fields.get("conditions"), "trigger": request.fields.get("trigger"),
                           "no_conditions": form.get("no_conditions") == "1"})
        return [_action(details, request.action, template_id=request.template_id)]
    templates = [_template_row(row) for row in _items(plan.get("templates"))]
    tids = [row["id"] for row in templates]
    if not tids or len(tids) != len(set(tids)) or (request.type == "rule" and tids != [request.rule]) or (
            request.type == "group" and any(row["group_id"] != request.rule_group for row in templates)):
        raise BridgeFailure("invalid_response")
    actions = []
    for entry in templates:
        snapshot = await _snapshot("template", item=entry["id"])
        details = snapshot.get("details")
        if not details or not details.get("execution_type"):
            warnings.append(f"Не удалось подтвердить действие шаблона {entry['id']}.")
        action = _action(details or {"name": entry["name"]}, "attach", template_id=entry["id"])
        actions.append({**action, "details": details})
    return actions


@router.post("/preview")
async def preview(request: PreviewInput, w: Who = Depends(who)):
    body, pairs = _preview_targets(request)
    allowed = _allowed(w)
    for account, aid in pairs:
        _allowed_pair(allowed, account, aid)
    if not pairs and not any(account == request.account for account, _ in allowed):
        raise HTTPException(403, "Профиль FBTool недоступен.")
    ensure_autorule_cache_tables()
    warnings, actions = [], []
    ok = False
    try:
        result = await _request("POST", "/autorules/preview", json=body)
        plan = result.get("preview")
        if result.get("ok") is not True or not isinstance(plan, dict) or result.get("fence_warnings"):
            raise BridgeFailure(_upstream_error(200, result, preview=True))
        _verify_preview(plan, request, pairs)
        actions = await _preview_actions(request, plan, pairs, warnings)
        ok = True
    except BridgeFailure as exc:
        warnings.append(exc.error["message"])
    return {"ok": ok, "read_only": True, "write_disabled_reason": READ_ONLY_REASON,
            "target_cabinets": [{"account": account, "ad_account_id": aid} for account, aid in pairs],
            "effective_actions": actions, "conflicts": [conflict for pair in pairs
                for conflict in _conflicts(pair, actions, _local_state(w, pair)[1])] if request.action == "attach" else [],
            "warnings": warnings}
