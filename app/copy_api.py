"""Private campaign-copy status; creation is authorized only by the AI message."""
import math
import re

from fastapi import APIRouter, Depends, HTTPException

from . import access, campaign_copies as C
from .api import Who, who

router = APIRouter(prefix='/api/fb/campaign-copies')

_FIELDS = {'id', 'conv_id', 'status', 'source_campaign_id', 'source_campaign_name',
           'campaign_id', 'campaign_name', 'account', 'ad_account', 'currency',
           'budget_total', 'error', 'url', 'created_at', 'updated_at', 'activate',
           'warning', 'budget_kind', 'policy_name'}
_META_ID = re.compile(r'[0-9]{1,30}\Z')


def _user(w: Who) -> int:
    uid = int(w.user['tg_id'])
    w.scope = access.scope_for(uid)
    if not w.scope.active or not w.scope.can_write:
        raise HTTPException(403, 'Доступ к заданиям копирования отозван')
    return uid


def _scalar(value) -> bool:
    return value is None or isinstance(value, (str, bool, int)) or (
        isinstance(value, float) and math.isfinite(value))


def _safe(row: dict) -> dict:
    """Whitelist nested DTOs; never serialize receipts, plans or source credentials."""
    result = {key: value for key, value in row.items() if key in _FIELDS and _scalar(value)}
    for name in ('counts', 'expected_counts'):
        values = row.get(name)
        if isinstance(values, dict):
            result[name] = {key: value for key, value in values.items()
                            if key in ('adsets', 'ads') and type(value) is int and value >= 0}
    ids = row.get('created_ids')
    result['created_ids'] = {name: [str(value) for value in ids.get(name, [])
                                   if isinstance(value, (str, int)) and not isinstance(value, bool)
                                   and _META_ID.fullmatch(str(value))]
                             for name in ('campaigns', 'adsets', 'ads')
                             if isinstance(ids, dict) and isinstance(ids.get(name), list)}
    result['missing'] = [value for value in row.get('missing', []) if isinstance(value, str)] \
        if isinstance(row.get('missing'), list) else []
    choices = row.get('choices')
    result['choices'] = {name: [{key: value for key, value in item.items()
                                 if key in ('id', 'name') and isinstance(value, (str, int))
                                 and not isinstance(value, bool)}
                                for item in choices[name] if isinstance(item, dict)]
                         for name in ('campaigns', 'cabinets', 'rules')
                         if isinstance(choices, dict) and isinstance(choices.get(name), list)}
    return result


def _error(error: C.CopyError) -> HTTPException:
    status = getattr(error, 'status_code', getattr(error, 'status', 409))
    return HTTPException(status if status in (400, 403, 404, 409, 422, 503) else 409, str(error))


@router.get('')
async def listing(w: Who = Depends(who)):
    try:
        return {'jobs': [_safe(row) for row in C.list_for(_user(w))]}
    except C.CopyError as error:
        raise _error(error) from None


@router.get('/{job_id}')
async def detail(job_id: str, w: Who = Depends(who)):
    try:
        return _safe(C.public(_user(w), job_id))
    except C.CopyError as error:
        raise _error(error) from None


@router.post('/{job_id}/cancel')
async def cancel(job_id: str, w: Who = Depends(who)):
    # Cancelling queued work stays available when the owner enables read-only mode.
    try:
        return _safe(await C.cancel(_user(w), job_id))
    except C.CopyError as error:
        raise _error(error) from None
