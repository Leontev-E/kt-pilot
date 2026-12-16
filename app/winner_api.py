"""Private status and cancellation for explicitly requested winner launches.

Creating a job belongs to the AI command path, where the original authenticated
message supplies authorization. Opening or refreshing this screen never creates ads.
"""
import math

from fastapi import APIRouter, Depends, HTTPException

from . import access, winner_launches as W
from .api import Who, who

router = APIRouter(prefix="/api/fb/winner-launches")

_FIELDS = {"id", "status", "campaign_id", "campaign_name", "due_samara", "due_at", "source_guarded", "conv_id",
           "budget_total", "error", "missing", "created_at", "updated_at", "unique_creative_count",
           "structure", "adsets_per_campaign", "adset_count", "ad_count"}
_CANDIDATE_FIELDS = {"filename", "profit", "leads", "sales", "budget", "small_sample"}
_CAMPAIGN_FIELDS = {"campaign_id", "adset_id", "ad_id", "filename", "budget", "status"}
_ADSET_FIELDS = {"slot", "adset_id", "ad_id", "budget", "status"}


def _user(w: Who) -> int:
    uid = int(w.user["tg_id"])
    w.scope = access.scope_for(uid)
    if not w.scope.active:
        raise HTTPException(403, "Доступ к заданию отозван")
    if not w.scope.can_write:
        raise HTTPException(403, "Задания запуска доступны баеру, тимлиду и овнеру")
    return uid


def _safe(row: dict) -> dict:
    """Keep service-internal receipts, source media and credential fields private."""
    result = {key: value for key, value in row.items() if key in _FIELDS}
    result["candidates"] = [{key: value for key, value in item.items() if key in _CANDIDATE_FIELDS}
                            for item in row.get("candidates", [])]
    result["campaigns"] = []
    for item in row.get("campaigns", []):
        if not isinstance(item, dict):
            continue
        campaign = {key: value for key, value in item.items() if key in _CAMPAIGN_FIELDS}
        if isinstance(item.get("adsets"), list):
            campaign["adsets"] = [
                {key: value for key, value in child.items()
                 if key in _ADSET_FIELDS and (value is None or isinstance(value, (str, int, float, bool)))}
                for child in item["adsets"] if isinstance(child, dict)]
        result["campaigns"].append(campaign)
    choices = row.get("choices") or {}
    result["choices"] = {name: [{key: str(item[key]) for key in ("id", "name") if key in item}
                               for item in choices.get(name, []) if isinstance(item, dict)]
                         for name in ("cabinets", "rules", "creative_counts") if isinstance(choices.get(name), list)}
    bounds = choices.get("budget_range")
    if isinstance(bounds, list) and len(bounds) == 2 and all(isinstance(value, (int, float)) and
            math.isfinite(value) and value >= 0 for value in bounds):
        result["choices"]["budget_range"] = bounds
    return result


def _error(error: W.WinnerError) -> HTTPException:
    status = getattr(error, "status", getattr(error, "status_code", 409))
    if status not in (400, 403, 404, 409, 422, 503):
        status = 409
    return HTTPException(status, str(error))


@router.get("")
async def listing(w: Who = Depends(who)):
    try:
        return {"jobs": [_safe(row) for row in W.list_for(_user(w))]}
    except W.WinnerError as error:
        raise _error(error) from None


@router.get("/{job_id}")
async def detail(job_id: str, w: Who = Depends(who)):
    try:
        return _safe(W.public(_user(w), job_id))
    except W.WinnerError as error:
        raise _error(error) from None


@router.post("/{job_id}/cancel")
async def cancel(job_id: str, w: Who = Depends(who)):
    # Cancellation narrows queued work and remains available in read-only mode.
    # The service owns the atomic claim/cancel race and never retries Meta POSTs.
    try:
        return _safe(await W.cancel(_user(w), job_id))
    except W.WinnerError as error:
        raise _error(error) from None
