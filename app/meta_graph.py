"""Bounded native Meta requests using an existing, registered FBTool profile.

Credentials are fetched for this context only. Callers must authorize every object
and persist their write receipt before calling: a transport failure never retries.
"""
from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl, quote, unquote, urlsplit

import httpx

from . import config, fbtool, bridge, providers

GRAPH_ORIGIN = 'https://graph.facebook.com'
VERSION = 'v24.0'
MAX_PAGES = 50
transport: httpx.AsyncBaseTransport | None = None
provider_transport: httpx.AsyncBaseTransport | None = None
_ID = re.compile(r'[0-9]{1,30}\Z')
_POST_ID = re.compile(r'[0-9]{1,30}_[0-9]{1,30}\Z')
_PATH = re.compile(r'(?:act_)?[0-9]{1,30}(?:/(?:campaigns|adsets|ads|adcreatives|insights|copies))?\Z')
_SECRET_KEYS = {'access_token', 'token', 'authorization', 'cookie', 'cookies', 'password', 'proxy', 'appsecret_proof'}


def _safe(text, secrets=()) -> str:
    value = str(text or '')
    for secret in sorted({str(x) for x in secrets if x}, key=len, reverse=True):
        value = value.replace(secret, '[redacted]').replace(quote(secret, safe=''), '[redacted]')
    value = re.sub(r'https?://[^\s<>"\']+', '[url]', value)
    value = re.sub(r'(?i)(access_token|authorization|cookie|password|proxy)([\s:=]+)[^\s,;]+', r'\1\2[redacted]', value)
    return value[:500]


def _integer(value):
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


class GraphError(RuntimeError):
    """Safe rejection or uncertain write outcome; never contains a request URL."""

    def __init__(self, error, *, ambiguous=False, retryable=False, secrets=()):
        raw = error if isinstance(error, dict) else {'message': str(error)}
        self.code = _integer(raw.get('code'))
        self.subcode = _integer(raw.get('error_subcode'))
        self.user_message = _safe(raw.get('error_user_msg') or raw.get('message') or 'Meta отклонила запрос', secrets)
        text = self.user_message + ' ' + str(raw.get('message') or '')
        self.checkpoint = self.code in (102, 190) or bool(re.search(
            r'checkpoint|authenticate|not a confirmed user|confirm.*identity|security check|log.?in|подтверд', text, re.I))
        self.ambiguous = bool(ambiguous)
        self.retryable = bool(retryable)
        self.error = {key: _safe(raw[key], secrets) for key in
                      ('message', 'error_user_title', 'error_user_msg') if raw.get(key)}
        if self.code is not None:
            self.error['code'] = self.code
        if self.subcode is not None:
            self.error['error_subcode'] = self.subcode
        prefix = 'Результат записи в Meta неизвестен; автоматический повтор запрещён. ' if ambiguous else 'Meta: '
        super().__init__(prefix + self.user_message)


def _route(value: str) -> str:
    value = str(value or '')
    if '\r' in value or '\n' in value:
        raise GraphError('Некорректный зарегистрированный прокси FBTool')
    if '://' not in value:
        if '@' in value:
            value = 'http://' + value
        else:
            parts = value.split(':', 3)
            if len(parts) == 4:
                host, port, user, password = parts
                value = 'http://' + quote(user, safe='') + ':' + quote(password, safe='') + '@' + host + ':' + port
            else:
                value = 'http://' + value
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme in ('http', 'https') and parsed.hostname and parsed.port
                 and parsed.path in ('', '/') and not parsed.query and not parsed.fragment)
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise GraphError('Некорректный зарегистрированный прокси FBTool')
    return value


def _cookie(value) -> tuple[str, list[str]]:
    try:
        rows = json.loads(value) if isinstance(value, str) and value.lstrip().startswith('[') else value
        if isinstance(rows, list):
            pairs = [(str(row['name']), str(row['value'])) for row in rows]
            cookie = '; '.join(name + '=' + content for name, content in pairs)
            secrets = [content for _, content in pairs]
        else:
            cookie = str(value or '')
            secrets = [part.split('=', 1)[-1].strip() for part in cookie.split(';')]
        if not cookie or '\r' in cookie or '\n' in cookie:
            raise ValueError
    except (KeyError, ValueError, TypeError):
        raise GraphError('Профиль FBTool не содержит корректную сессию Meta') from None
    return cookie, secrets


async def _provider(client, endpoint):
    base = (config.settings.fbtool_base_url or 'https://fbtool.pro/api').rstrip('/') + '/'
    try:
        response = await client.get(base + endpoint,
                                    params={'key': config.settings.fbtool_key})
        data = response.json()
    except (httpx.HTTPError, ValueError):
        raise GraphError('FBTool недоступен при получении профиля Meta') from None
    if not isinstance(data, dict):
        raise GraphError('FBTool вернул некорректный профиль Meta')
    fbtool._note_request(data.get('requestsLeft'))
    if response.status_code != 200 or data.get('success') is False:
        raise GraphError('FBTool отклонил получение профиля Meta')
    return fbtool._items(data)


def _encoded(params):
    return {key: json.dumps(value, ensure_ascii=False, separators=(',', ':'))
            if isinstance(value, (dict, list, bool)) else value
            for key, value in params.items() if value is not None}


class Graph:
    def __init__(self, client, secrets):
        self._client = client
        self._secrets = secrets

    def _clean(self, value):
        if isinstance(value, dict):
            if value.get('error'):
                raise GraphError(value['error'], secrets=self._secrets)
            if isinstance(value.get('paging'), dict) and value['paging'].get('next'):
                raise GraphError('Неполный вложенный отчёт Meta: запросите список отдельным запросом')
            return {key: self._clean(item) for key, item in value.items()
                    if key != 'paging' and key.lower() not in _SECRET_KEYS}
        if isinstance(value, list):
            return [self._clean(item) for item in value]
        if isinstance(value, str):
            # Presentation cookies such as dpr=1 or locale=ru_RU also occur in
            # ordinary IDs and labels. Only distinctive credential values may
            # be replaced within successful data; error redaction stays strict.
            for secret in sorted({str(x) for x in self._secrets if x and len(str(x)) >= 8},
                                 key=len, reverse=True):
                value = value.replace(secret, '[redacted]')
        return value

    async def _request(self, path, method, params):
        attempts = 3 if method == 'GET' else 1
        for attempt in range(attempts):
            try:
                return await self._request_once(path, method, params)
            except GraphError as error:
                if not error.retryable or attempt + 1 >= attempts:
                    raise
                await asyncio.sleep(0.5 * (attempt + 1))

    async def _request_once(self, path, method, params):
        try:
            response = await self._client.request(method, GRAPH_ORIGIN + '/' + VERSION + '/' + path,
                params=_encoded(params) if method == 'GET' else None,
                data=_encoded(params) if method == 'POST' else None)
        except httpx.HTTPError:
            raise GraphError('Сбой соединения с Meta', ambiguous=method == 'POST', retryable=True) from None
        try:
            data = response.json()
        except ValueError:
            raise GraphError('Некорректный ответ Meta', ambiguous=method == 'POST',
                             retryable=response.status_code >= 500) from None
        if isinstance(data, dict) and data.get('error'):
            error = data['error']
            # A structured server/transient error is no stronger a receipt than a
            # dropped response: Meta may have committed before the failure. Keep
            # these writes unresolved so the caller cannot submit them again.
            transient = isinstance(error, dict) and bool(error.get('is_transient'))
            retryable = response.status_code >= 500 or transient
            ambiguous = method == 'POST' and retryable
            raise GraphError(error, ambiguous=ambiguous, retryable=retryable, secrets=self._secrets)
        if not 200 <= response.status_code < 300 or not isinstance(data, dict):
            raise GraphError('Meta вернула неожиданный ответ', ambiguous=method == 'POST',
                             retryable=response.status_code >= 500)
        if data.get('success') is False:
            raise GraphError('Meta не подтвердила выполнение запроса')
        if method == 'POST' and not data:
            raise GraphError('Meta не вернула квитанцию записи', ambiguous=True)
        return data

    async def call(self, path: str, method: str = 'GET', **params) -> dict:
        method = str(method).upper()
        if method not in ('GET', 'POST') or not isinstance(path, str) or (path and not (
                _PATH.fullmatch(path) or method == 'GET' and _POST_ID.fullmatch(path))):
            raise GraphError('Недопустимый путь или метод Meta')
        if any(key.lower() in _SECRET_KEYS for key in params):
            raise GraphError('Нельзя заменять учётные данные профиля Meta')
        if not path:
            ids = str(params.get('ids') or '').split(',')
            if method != 'GET' or len(ids) > 50 or not all(_ID.fullmatch(i) for i in ids):
                raise GraphError('Для запроса Meta нужны от 1 до 50 числовых ID')
        data = await self._request(path, method, params)
        if method != 'GET':
            return self._clean(data)
        page = data
        rows = list(data['data']) if isinstance(data.get('data'), list) else None
        pages = 1
        seen = set()
        while (page.get('paging') or {}).get('next'):
            if rows is None or pages >= MAX_PAGES:
                raise GraphError('Неполный отчёт Meta: предел 50 страниц')
            next_url = page['paging']['next']
            try:
                url = urlsplit(next_url)
                valid = (url.scheme == 'https' and url.hostname == 'graph.facebook.com'
                         and url.port in (None, 443) and not url.username and not url.password
                         and url.path == '/' + VERSION + '/' + path and not url.fragment)
            except (ValueError, TypeError):
                valid = False
            if not valid or next_url in seen:
                raise GraphError('Неполный отчёт Meta: некорректная пагинация')
            seen.add(next_url)
            next_params = {key: value for key, value in parse_qsl(url.query, keep_blank_values=True)
                           if key.lower() not in _SECRET_KEYS}
            page = await self._request(path, 'GET', next_params)
            if not isinstance(page.get('data'), list):
                raise GraphError('Неполный отчёт Meta: отсутствуют строки страницы')
            rows.extend(page['data'])
            pages += 1
        if rows is not None:
            data['data'] = rows
        data.pop('paging', None)
        return self._clean(data)


@asynccontextmanager
async def profile(account: str):
    """Open only the numeric profile and proxy currently registered in FBTool."""
    if isinstance(account, str) and providers.bulka_external_id(account):
        raise GraphError("Для этого профиля выбран сервис Булка")
    if not isinstance(account, str) or not _ID.fullmatch(account):
        raise GraphError('Некорректный номер профиля FBTool')
    if bridge.enabled():
        try:source=await bridge.call('GET','/meta-profile',params={'account':account})
        except bridge.BridgeError as error:raise GraphError(str(error)) from None
        if not isinstance(source,dict) or source.get('id')!=account:
            raise GraphError('FBTool-мост вернул другой профиль Meta')
        raw_proxy=source.get('proxy')
    else:
        if not config.settings.fbtool_key or not fbtool.can_spend(2,on_demand=True):
            raise GraphError('FBTool не подключён или исчерпан лимит получения профиля')
        async with httpx.AsyncClient(timeout=60,transport=provider_transport,trust_env=False,follow_redirects=False) as provider:
            accounts=await _provider(provider,'get-accounts')
            sources=[row for row in accounts if str(row.get('id'))==account]
            if len(sources)!=1:raise GraphError('Профиль FBTool не найден однозначно')
            source=sources[0];proxies=await _provider(provider,'get-proxy')
        routes=[row for row in proxies if str(row.get('id'))==str(source.get('proxy'))]
        if len(routes)!=1 or not source.get('proxy'):raise GraphError('Для профиля FBTool нет зарегистрированного прокси')
        raw_proxy=routes[0].get('proxy')
    proxy=_route(raw_proxy)
    token = str(source.get('access_token') or '')
    cookie, cookie_secrets = _cookie(source.get('cookie'))
    user_agent = str(source.get('user_agent') or '')
    if not token:
        raise GraphError('FBTool не передал токен Meta для профиля ' + account + '. Обновите вход этого профиля в FBTool')
    if not user_agent or any(c in token + user_agent for c in '\r\n'):
        raise GraphError('Профиль FBTool не содержит действительные данные входа Meta')
    route = urlsplit(proxy)
    secrets = [token, cookie, config.settings.fbtool_key, proxy, raw_proxy,
               unquote(route.username or ''), unquote(route.password or ''), *cookie_secrets]
    try:
        async with httpx.AsyncClient(timeout=90, transport=transport,
                proxy=proxy if transport is None else None, trust_env=False, follow_redirects=False,
                headers={'Authorization': 'Bearer ' + token, 'Cookie': cookie, 'User-Agent': user_agent}) as client:
            yield Graph(client, secrets)
    except httpx.HTTPError:
        raise GraphError('Не удалось открыть зарегистрированный маршрут Meta') from None
