"""Real FBTool task errors must reach buyers and stop repeated account-auth failures."""
from app import bridge, launches
from tests.test_launches import AD1, AD2, fb, job, run_batch  # noqa: F401


META_AUTH_ERROR = (
    'This request requires the user to take a pending action '
    'We think someone may have tried to access your account without permission. '
    "For your protection, you won't be able to create or modify ads until you authenticate your account in Ads Manager."
)


def test_meta_auth_failure_is_explained_and_remaining_uploads_are_not_submitted(fb, monkeypatch):
    async def failed_upload(_uid):
        return {'tasks': [{'status': 'Ошибка', 'failed': True, 'error': META_AUTH_ERROR,
                           'log': [{'text': 'Создаем объявление #1 - ' + META_AUTH_ERROR}]}],
                'failed': 1, 'finished': True}

    monkeypatch.setattr(bridge, 'upload_info', failed_upload)
    result = run_batch([job(AD1, 'first.jpg'), job(AD2, 'second.jpg')])

    assert len(fb.launched) == 1
    assert [j['status'] for j in result['jobs']] == ['requires_verification', 'interrupted']
    assert result['jobs'][0]['error_code'] == 'meta_auth_required'
    assert 'Ads Manager' in result['jobs'][0]['error']
    assert 'подтвердить' in result['jobs'][0]['error']
    assert 'повтор' in result['jobs'][1]['error']


def test_failed_task_detail_is_used_instead_of_generic_status(fb, monkeypatch):
    async def failed_upload(_uid):
        return {'tasks': [{'status': 'Залито успешно', 'ok': True, 'log': []},
                          {'status': 'Ошибка', 'failed': True, 'error': 'Video format is not supported', 'log': []}],
                'failed': 1, 'finished': True}

    monkeypatch.setattr(bridge, 'upload_info', failed_upload)
    result = run_batch([job(AD1, 'first.jpg')])
    assert 'Video format is not supported' in result['jobs'][0]['error']
    assert result['jobs'][0]['status'] == 'failed'


def test_error_without_details_reports_the_actual_failed_step(fb, monkeypatch):
    async def failed_upload(_uid):
        return {'tasks': [{'status': 'Ошибка', 'failed': True,
                           'log': [{'text': 'Получаем id для Instagram', 'failed': True}]}],
                'failed': 1, 'finished': True}

    monkeypatch.setattr(bridge, 'upload_info', failed_upload)
    result = run_batch([job(AD1, 'first.jpg')])
    assert 'Получаем id для Instagram' in result['jobs'][0]['error']


def test_diagnostic_messages_never_expose_url_tokens(fb, monkeypatch):
    async def failed_upload(_uid):
        return {'tasks': [{'status': 'Ошибка', 'failed': True,
                           'error': 'Invalid token access_token=secret123 at https://example.org/?token=hidden456',
                           'log': []}], 'failed': 1, 'finished': True}

    monkeypatch.setattr(bridge, 'upload_info', failed_upload)
    result = run_batch([job(AD1, 'first.jpg')])
    assert 'secret123' not in str(result)
    assert 'hidden456' not in str(result)
    assert 'Invalid' in result['jobs'][0]['error']


def test_diagnostic_messages_hide_bearer_authorization():
    text = launches._upload_text('Meta rejected request with Authorization: Bearer sensitivevalue123')
    assert 'sensitivevalue123' not in text
