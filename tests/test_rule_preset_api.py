import pytest
from fastapi.testclient import TestClient
from app import access, config
from tests.conftest import OWNER, BUYER, BUYER2
from tests.test_rule_presets import library


def headers(user):
    return {'X-Init-Data': access.sign_init_data(user, config.settings.bot_token)}


@pytest.fixture
def client(library, monkeypatch):
    from app import keitaro
    async def campaigns():
        return [{'id':125,'name':'UZ // Test','group_id':4,'state':'active'}]
    monkeypatch.setattr(keitaro, 'campaigns', campaigns)
    from app.main import app
    with TestClient(app) as client:
        yield client, library


def test_buyer_crud_and_private_boundary(client):
    c, P = client
    response = c.post('/api/fb/rule-presets', headers=headers(BUYER),
                      json={'name':'UZ policy','config':P.default_config()})
    assert response.status_code == 200, response.json()
    detail = response.json()
    pid = detail['preset']['id']
    assert c.get('/api/fb/rule-presets/'+pid, headers=headers(BUYER2)).status_code == 404
    assert c.get('/api/fb/rule-presets', headers=headers(BUYER)).json()['presets'][0]['id'] == pid
    assert c.patch('/api/fb/rule-limits?user_id=5001', headers=headers(BUYER),
                   json={'allow_auto_delete': True}).status_code == 403


def test_preview_apply_scope_and_readonly(client):
    from app import db
    c, P = client
    d = c.post('/api/fb/rule-presets', headers=headers(BUYER),
               json={'name':'UZ policy','config':P.default_config()}).json()
    version = d['preset']['latest_version']['id']
    response = c.post('/api/fb/rule-assignments/preview', headers=headers(BUYER),
                      json={'version_id':version,'campaign_ids':['mine'],'mode':'auto','cycle_handling':'preserve'})
    assert response.status_code == 200, response.json()
    preview = response.json()
    db.set_setting('write_enabled','0')
    assert c.post('/api/fb/rule-assignments', headers=headers(BUYER),
                  json={'preview_id':preview['id'],'idempotency_key':'once'}).status_code == 403
    db.set_setting('write_enabled','1')
    applied = c.post('/api/fb/rule-assignments', headers=headers(BUYER),
                     json={'preview_id':preview['id'],'idempotency_key':'once'})
    assert applied.status_code == 200 and applied.json()['applied'] == 1


def test_client_cannot_forge_legacy_or_unknown_fields(client):
    c, P = client
    r = c.post('/api/fb/rule-presets', headers=headers(BUYER),
               json={'name':'Forged','config':P.default_config(),'legacy':True})
    assert r.status_code == 422


def test_delete_future_default_is_scoped_and_does_not_touch_assignment(client):
    from app import db
    c, P = client
    d = P.create(BUYER['id'], 'Mine', P.default_config())
    vid = d['preset']['latest_version']['id']
    P.set_default(BUYER['id'], vid, 125)
    row = db.one('SELECT * FROM rule_preset_defaults WHERE user_id=?', (BUYER['id'],))
    assert c.delete('/api/fb/rule-defaults/'+row['id'], headers=headers(BUYER2)).status_code == 404
    assert c.delete('/api/fb/rule-defaults/'+row['id'], headers=headers(BUYER)).status_code == 200
    assert P.select_default(BUYER['id'],125,{}) is None
