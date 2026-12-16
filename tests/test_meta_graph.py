"""Native Meta transport: no live requests and no replay of ambiguous writes."""
import asyncio
import json

import httpx
import pytest

from app import config, meta_graph as M


TOKEN = 'profile-secret-token'
PROXY = 'proxy.example:8080:route-user:route-secret'
COOKIE = 'session-secret'


@pytest.fixture
def graph_env(env, monkeypatch):
    seen = []

    def provider(request):
        seen.append(request)
        if request.url.path.endswith('/get-accounts'):
            return httpx.Response(200, json={'data': [{'id': '19039100', 'access_token': TOKEN,
                'cookie': json.dumps([{'name': 'c_user', 'value': COOKIE}]),
                'user_agent': 'registered-agent', 'proxy': '42'}], 'requestsLeft': 80})
        if request.url.path.endswith('/get-proxy'):
            return httpx.Response(200, json={'data': [{'id': '42', 'proxy': PROXY}], 'requestsLeft': 79})
        raise AssertionError('Unexpected provider endpoint')

    monkeypatch.setattr(M, 'provider_transport', httpx.MockTransport(provider))
    return seen


def run(coro):
    return asyncio.run(coro)


def test_profile_uses_registered_route_and_header_auth(graph_env, monkeypatch):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={'id': '123', 'name': 'Allowed campaign'})
    monkeypatch.setattr(M, 'transport', httpx.MockTransport(handler))
    async def check():
        async with M.profile('19039100') as graph:
            result = await graph.call('123', fields='id,name')
        assert result == {'id': '123', 'name': 'Allowed campaign'}
    run(check())
    request = calls[0]
    assert request.url.host == 'graph.facebook.com' and request.url.path == '/v24.0/123'
    assert request.headers['Authorization'] == 'Bearer ' + TOKEN
    assert request.headers['Cookie'] == 'c_user=' + COOKIE
    assert request.headers['User-Agent'] == 'registered-agent'
    assert 'access_token' not in request.url.params and TOKEN not in str(request.url)
    assert [r.url.path for r in graph_env] == ['/api/get-accounts', '/api/get-proxy']


@pytest.mark.parametrize('account', ['19039100/ads', 'https://evil.example', '../1', ' 19039100', ''])
def test_invalid_profile_is_rejected_before_provider_request(graph_env, account):
    async def check():
        with pytest.raises(M.GraphError):
            async with M.profile(account):
                pass
    run(check())
    assert graph_env == []


@pytest.mark.parametrize('path', ['https://evil.example/123', '//evil.example/123', '../123',
                                  '123?access_token=x', '123/pictures', '123/ads/456'])
def test_graph_paths_cannot_escape_allowed_edges(graph_env, monkeypatch, path):
    calls=[]
    monkeypatch.setattr(M, 'transport', httpx.MockTransport(lambda r: calls.append(r)))
    async def check():
        async with M.profile('19039100') as graph:
            with pytest.raises(M.GraphError):
                await graph.call(path)
    run(check())
    assert not calls


def test_get_multi_ids_is_bounded_and_post_to_root_is_forbidden(graph_env, monkeypatch):
    calls=[]
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={'123': {'id': '123'}, '456': {'id': '456'}})
    monkeypatch.setattr(M, 'transport', httpx.MockTransport(handler))
    async def check():
        async with M.profile('19039100') as graph:
            assert (await graph.call('', ids='123,456', fields='id'))['456']['id'] == '456'
            for kwargs in ({'ids': '123,evil'}, {'ids': ','.join(str(i) for i in range(51))}, {}):
                with pytest.raises(M.GraphError):
                    await graph.call('', **kwargs)
            with pytest.raises(M.GraphError):
                await graph.call('', method='POST', ids='123')
    run(check())
    assert len(calls)==1


def test_pagination_strips_embedded_access_token_and_paging_output(graph_env, monkeypatch):
    calls=[]
    def handler(request):
        calls.append(request)
        if len(calls)==1:
            return httpx.Response(200, json={'data': [{'id': '1'}], 'paging': {
                'next': 'https://graph.facebook.com/v24.0/123/ads?after=cursor&access_token='+TOKEN}})
        assert 'access_token' not in request.url.params
        return httpx.Response(200, json={'data': [{'id': '2'}]})
    monkeypatch.setattr(M, 'transport', httpx.MockTransport(handler))
    async def check():
        async with M.profile('19039100') as graph:
            assert await graph.call('123/ads') == {'data': [{'id': '1'}, {'id': '2'}]}
    run(check())
    assert len(calls)==2 and all(TOKEN not in str(r.url) for r in calls)


@pytest.mark.parametrize('next_url', ['https://evil.example/v24.0/123/ads',
    'http://graph.facebook.com/v24.0/123/ads', 'https://graph.facebook.com/v24.0/456/ads',
    'https://user:pass@graph.facebook.com/v24.0/123/ads', 'https://graph.facebook.com:444/v24.0/123/ads'])
def test_foreign_or_changed_pagination_is_not_followed(graph_env, monkeypatch, next_url):
    calls=[]
    def handler(request):
        calls.append(request)
        return httpx.Response(200,json={'data': [], 'paging': {'next': next_url}})
    monkeypatch.setattr(M,'transport',httpx.MockTransport(handler))
    async def check():
        async with M.profile('19039100') as graph:
            with pytest.raises(M.GraphError):
                await graph.call('123/ads')
    run(check())
    assert len(calls)==1


def test_pagination_over_limit_fails_instead_of_returning_partial_data(graph_env, monkeypatch):
    calls=[]
    def handler(request):
        calls.append(request)
        return httpx.Response(200,json={'data': [{'id': str(len(calls))}], 'paging': {
            'next': 'https://graph.facebook.com/v24.0/123/ads?after='+str(len(calls))}})
    monkeypatch.setattr(M,'transport',httpx.MockTransport(handler))
    async def check():
        async with M.profile('19039100') as graph:
            with pytest.raises(M.GraphError,match='50'):
                await graph.call('123/ads')
    run(check())
    assert len(calls)==50


def test_nested_partial_edges_are_rejected_not_silently_accepted(graph_env, monkeypatch):
    monkeypatch.setattr(M,'transport',httpx.MockTransport(lambda r:httpx.Response(200,json={
        'id':'123', 'ads': {'data':[{'id':'1'}], 'paging':{'next':'https://graph.facebook.com/v24.0/123/ads?after=2'}}})))
    async def check():
        async with M.profile('19039100') as graph:
            with pytest.raises(M.GraphError,match='[Нн]еполн'):
                await graph.call('123',fields='ads{id}')
    run(check())


def test_post_timeout_is_ambiguous_and_is_never_retried(graph_env, monkeypatch):
    calls=[]
    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout('secret '+TOKEN+' https://graph.facebook.com?access_token='+TOKEN,request=request)
    monkeypatch.setattr(M,'transport',httpx.MockTransport(handler))
    async def check():
        async with M.profile('19039100') as graph:
            with pytest.raises(M.GraphError) as caught:
                await graph.call('act_123/campaigns',method='POST',name='test',status='PAUSED')
            assert caught.value.ambiguous and TOKEN not in str(caught.value)
            assert 'https://' not in str(caught.value)
    run(check())
    assert len(calls)==1


def test_checkpoint_error_is_safe_and_definitively_rejected(graph_env, monkeypatch):
    def handler(request):
        return httpx.Response(400,json={'error': {'code':190,'error_subcode':459,
            'message':'Authenticate https://example.invalid/?access_token='+TOKEN,
            'error_user_msg':'Confirm login '+TOKEN+' '+COOKIE+' route-secret'}})
    monkeypatch.setattr(M,'transport',httpx.MockTransport(handler))
    async def check():
        async with M.profile('19039100') as graph:
            with pytest.raises(M.GraphError) as caught:
                await graph.call('act_123/campaigns',method='POST',name='test')
            error=caught.value
            assert error.code==190 and error.subcode==459 and error.checkpoint
            assert not error.ambiguous
            for value in (TOKEN, COOKIE, 'route-secret','https://'):
                assert value not in str(error) and value not in json.dumps(error.error)
    run(check())


@pytest.mark.parametrize('status,body', [(502,'broken'), (200,'not json')])
def test_unknown_post_response_is_ambiguous(graph_env,monkeypatch,status,body):
    monkeypatch.setattr(M,'transport',httpx.MockTransport(lambda r:httpx.Response(status,text=body)))
    async def check():
        async with M.profile('19039100') as graph:
            with pytest.raises(M.GraphError) as caught:
                await graph.call('act_123/campaigns',method='POST',name='test')
            assert caught.value.ambiguous
    run(check())


def test_missing_proxy_never_falls_back_to_direct_connection(graph_env,monkeypatch):
    calls=[]
    def provider(request):
        if request.url.path.endswith('/get-accounts'):
            return httpx.Response(200,json={'data':[{'id':'19039100','access_token':TOKEN,
                'cookie':'c_user='+COOKIE,'user_agent':'test','proxy':'missing'}]})
        return httpx.Response(200,json={'data':[]})
    monkeypatch.setattr(M,'provider_transport',httpx.MockTransport(provider))
    monkeypatch.setattr(M,'transport',httpx.MockTransport(lambda r:calls.append(r)))
    async def check():
        with pytest.raises(M.GraphError):
            async with M.profile('19039100'):
                pass
    run(check())
    assert not calls


def test_caller_cannot_override_profile_credentials(graph_env,monkeypatch):
    calls=[]
    monkeypatch.setattr(M,'transport',httpx.MockTransport(lambda r:calls.append(r)))
    async def check():
        async with M.profile('19039100') as graph:
            with pytest.raises(M.GraphError):
                await graph.call('123',access_token='other')
    run(check())
    assert not calls


def test_post_form_uses_json_for_structured_params(graph_env,monkeypatch):
    calls=[]
    def handler(request):
        calls.append(request)
        return httpx.Response(200,json={'id':'789'})
    monkeypatch.setattr(M,'transport',httpx.MockTransport(handler))
    async def check():
        async with M.profile('19039100') as graph:
            assert await graph.call('act_123/adsets',method='POST',targeting={'countries':['UZ']},is_dynamic_creative=False)=={'id':'789'}
    run(check())
    from urllib.parse import parse_qs
    form=parse_qs(calls[0].content.decode())
    assert json.loads(form['targeting'][0])=={'countries':['UZ']}
    assert form['is_dynamic_creative']==['false'] and 'access_token' not in form


def test_redirect_response_is_not_treated_as_completed_write(graph_env, monkeypatch):
    monkeypatch.setattr(M,'transport',httpx.MockTransport(lambda r:httpx.Response(302,
        headers={'Location':'https://evil.example/'},json={'id':'not-a-receipt'})))
    async def check():
        async with M.profile('19039100') as graph:
            with pytest.raises(M.GraphError) as caught:
                await graph.call('act_123/campaigns',method='POST',name='test')
            assert caught.value.ambiguous
    run(check())


def test_percent_encoded_proxy_password_is_redacted_in_raw_meta_error(graph_env,monkeypatch):
    def provider(request):
        if request.url.path.endswith('/get-accounts'):
            return httpx.Response(200,json={'data':[{'id':'19039100','access_token':TOKEN,
                'cookie':'c_user='+COOKIE,'user_agent':'test','proxy':'42'}]})
        return httpx.Response(200,json={'data':[{'id':'42','proxy':'host.example:80:user:p:a:ss'}]})
    monkeypatch.setattr(M,'provider_transport',httpx.MockTransport(provider))
    monkeypatch.setattr(M,'transport',httpx.MockTransport(lambda r:httpx.Response(400,
        json={'error':{'message':'Proxy failed p:a:ss'}})))
    async def check():
        async with M.profile('19039100') as graph:
            with pytest.raises(M.GraphError) as caught:
                await graph.call('123')
            assert 'p:a:ss' not in str(caught.value)
    run(check())


@pytest.mark.parametrize('result,ambiguous', [({},True), ({'success':False},False)])
def test_post_without_success_receipt_is_not_accepted(graph_env,monkeypatch,result,ambiguous):
    monkeypatch.setattr(M,'transport',httpx.MockTransport(lambda r:httpx.Response(200,json=result)))
    async def check():
        async with M.profile('19039100') as graph:
            with pytest.raises(M.GraphError) as caught:
                await graph.call('123',method='POST',status='PAUSED')
            assert caught.value.ambiguous is ambiguous
    run(check())


@pytest.mark.parametrize('status,error', [
    (503, {'code': 2, 'message': 'Temporary server failure'}),
    (500, {'code': 1, 'is_transient': False, 'message': 'Internal failure'}),
    (400, {'code': 2, 'is_transient': True, 'message': 'Temporary service failure'}),
])
def test_post_server_or_transient_error_does_not_prove_write_was_rejected(
        graph_env, monkeypatch, status, error):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(status, json={'error': error})
    monkeypatch.setattr(M, 'transport', httpx.MockTransport(handler))
    async def check():
        async with M.profile('19039100') as graph:
            with pytest.raises(M.GraphError) as caught:
                await graph.call('act_123/campaigns', method='POST', name='test')
            assert caught.value.ambiguous is True
            assert caught.value.code == error['code']
    run(check())
    assert len(calls) == 1


@pytest.mark.parametrize('status,error', [
    (400, {'code': 190, 'message': 'Authenticate the account'}),
    (403, {'code': 200, 'message': 'Missing permission'}),
    (400, {'code': 100, 'message': 'Invalid parameter'}),
])
def test_definitive_post_auth_and_validation_errors_remain_rejections(
        graph_env, monkeypatch, status, error):
    monkeypatch.setattr(M, 'transport', httpx.MockTransport(
        lambda request: httpx.Response(status, json={'error': error})))
    async def check():
        async with M.profile('19039100') as graph:
            with pytest.raises(M.GraphError) as caught:
                await graph.call('act_123/campaigns', method='POST', name='test')
            assert caught.value.ambiguous is False
    run(check())


def test_transient_read_error_is_not_an_ambiguous_write(graph_env, monkeypatch):
    monkeypatch.setattr(M, 'transport', httpx.MockTransport(lambda request: httpx.Response(
        503, json={'error': {'code': 2, 'is_transient': True, 'message': 'Temporary failure'}})))
    async def check():
        async with M.profile('19039100') as graph:
            with pytest.raises(M.GraphError) as caught:
                await graph.call('123')
            assert caught.value.ambiguous is False
    run(check())


def test_common_short_cookie_values_do_not_corrupt_meta_ids_or_labels(graph_env, monkeypatch):
    user_id, session_cookie = '100055501234567', 'long-auth-cookie-xs-secret'
    def provider(request):
        if request.url.path.endswith('/get-accounts'):
            return httpx.Response(200, json={'data': [{'id': '19039100', 'access_token': TOKEN,
                'cookie': json.dumps([
                    {'name': 'c_user', 'value': user_id},
                    {'name': 'xs', 'value': session_cookie},
                    {'name': 'dpr', 'value': '1'},
                    {'name': 'm_pixel_ratio', 'value': '1'},
                    {'name': 'locale', 'value': 'ru_RU'},
                ]), 'user_agent': 'registered-agent', 'proxy': '42'}]})
        return httpx.Response(200, json={'data': [{'id': '42', 'proxy': PROXY}]})
    monkeypatch.setattr(M, 'provider_transport', httpx.MockTransport(provider))
    def handler(request):
        if request.url.path.endswith('/123'):
            return httpx.Response(200, json={'data': [
                {'id': '120255154452180066', 'name': 'Creative 1 ru_RU',
                 'diagnostic': TOKEN + ' ' + session_cookie + ' ' + user_id},
            ]})
        return httpx.Response(400, json={'error': {
            'code': 190, 'message': TOKEN + ' ' + session_cookie + ' ' + user_id + ' route-secret',
        }})
    monkeypatch.setattr(M, 'transport', httpx.MockTransport(handler))
    async def check():
        async with M.profile('19039100') as graph:
            result = await graph.call('123')
            assert result['data'][0]['id'] == '120255154452180066'
            assert result['data'][0]['name'] == 'Creative 1 ru_RU'
            for secret in (TOKEN, session_cookie, user_id):
                assert secret not in result['data'][0]['diagnostic']
            with pytest.raises(M.GraphError) as caught:
                await graph.call('456')
            for secret in (TOKEN, session_cookie, user_id, 'route-secret'):
                assert secret not in str(caught.value)
                assert secret not in json.dumps(caught.value.error)
    run(check())


def test_get_retries_one_connection_error_without_changing_request(graph_env, monkeypatch):
    calls = []
    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError('unavailable ' + TOKEN, request=request)
        return httpx.Response(200, json={'id': '123'})
    monkeypatch.setattr(M, 'transport', httpx.MockTransport(handler))
    async def check():
        async with M.profile('19039100') as graph:
            assert await graph.call('123', fields='id') == {'id': '123'}
    run(check())
    assert len(calls) == 2
    assert calls[0].url == calls[1].url


def test_paginated_get_retries_only_failed_page(graph_env, monkeypatch):
    calls = []
    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(200, json={'data': [{'id': '1'}], 'paging': {
                'next': 'https://graph.facebook.com/v24.0/123/ads?after=next-cursor'}})
        if len(calls) == 2:
            return httpx.Response(503, json={'error': {'code': 2, 'is_transient': True,
                                                       'message': 'Temporary failure'}})
        return httpx.Response(200, json={'data': [{'id': '2'}]})
    monkeypatch.setattr(M, 'transport', httpx.MockTransport(handler))
    async def check():
        async with M.profile('19039100') as graph:
            assert await graph.call('123/ads') == {'data': [{'id': '1'}, {'id': '2'}]}
    run(check())
    assert len(calls) == 3
    assert calls[1].url == calls[2].url


@pytest.mark.parametrize('status,error', [
    (503, {'code': 2, 'message': 'Temporary failure'}),
    (400, {'code': 2, 'is_transient': True, 'message': 'Temporary failure'}),
])
def test_retryable_get_failure_stops_after_three_attempts(graph_env, monkeypatch, status, error):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(status, json={'error': error})
    monkeypatch.setattr(M, 'transport', httpx.MockTransport(handler))
    async def check():
        async with M.profile('19039100') as graph:
            with pytest.raises(M.GraphError) as caught:
                await graph.call('123')
            assert caught.value.retryable is True
            assert caught.value.ambiguous is False
    run(check())
    assert len(calls) == 3


def test_get_checkpoint_is_not_retried(graph_env, monkeypatch):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(400, json={'error': {'code': 190, 'message': 'Authenticate ' + TOKEN}})
    monkeypatch.setattr(M, 'transport', httpx.MockTransport(handler))
    async def check():
        async with M.profile('19039100') as graph:
            with pytest.raises(M.GraphError) as caught:
                await graph.call('123')
            assert caught.value.retryable is False
            assert caught.value.checkpoint is True
            assert TOKEN not in str(caught.value)
    run(check())
    assert len(calls) == 1
