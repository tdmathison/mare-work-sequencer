from email.message import Message
import io
import ssl
import zipfile
from urllib.error import HTTPError, URLError

import pytest

from app import app, db
import dropzone
from test_api import make_user
from test_indicators import setup
from user_features import MASTER_KEY

PREFIX = '/account/features/dropzone'
ADDRESS = 'https://dropzone.example.test/dz'


@pytest.mark.parametrize('address', [
    'http://dz.example.test', 'https://name:secret@dz.example.test',
    'https://dz.example.test/../other', 'https://dz.example.test/%2e%2e',
    'https://dz.example.test?other=true', 'https://dz.example.test#other',
    'https://dz.example.test:0', 'https://dz.example.test/dz\\other',
])
def test_rejects_invalid_dropzone_addresses(address):
    with pytest.raises(ValueError):
        dropzone.normalize_destination(address)


def test_approved_destination_is_exact_and_supports_base_paths(monkeypatch):
    monkeypatch.setenv('MWS_DROPZONE_APPROVED_URLS', ADDRESS)
    assert dropzone.approved_destination('https://DROPZONE.example.test:443/dz/') == ADDRESS
    for value in (ADDRESS + '/other', 'https://dropzone.example.test', 'https://dropzone.example.test:8443/dz'):
        with pytest.raises(ValueError, match='not approved'):
            dropzone.approved_destination(value)


def test_dropzone_credentials_and_connection_are_personal(monkeypatch):
    monkeypatch.setenv('MWS_DROPZONE_APPROVED_URLS', ADDRESS)
    monkeypatch.setitem(app.config, MASTER_KEY, 'ab' * 32)
    client, case_id, post = setup()
    features = client.get('/settings/features')
    assert features.text.index('id="user-features"') < features.text.index('id="dropzone-feature"')
    assert 'name="address" maxlength="500" inputmode="url"' in features.text
    assert 'Defaults to <code>infected</code>' in features.text
    assert post(PREFIX + '/test').status_code == 403
    assert post(PREFIX, enabled='1').status_code == 303
    assert client.post(PREFIX + '/settings', data={'operation': 'save'}).status_code == 403
    assert post(PREFIX + '/settings', operation='save', address='https://not-approved.example.test',
                api_token='private-token-fixture').status_code == 303
    assert 'not approved' in client.get('/settings/features').text
    assert post(PREFIX + '/settings', operation='save', address=ADDRESS,
                api_token='private-token-fixture').status_code == 303

    with app.app_context():
        analyst = db().execute("SELECT * FROM users WHERE username='ioc-user'").fetchone()
        encrypted = db().execute("SELECT ciphertext FROM user_feature_credentials WHERE feature_key='dropzone'").fetchone()[0]
        assert b'private-token-fixture' not in encrypted
        assert dropzone.credential_bundle(db(), analyst) == {'token': 'private-token-fixture', 'password': 'infected'}

    class Response(io.BytesIO):
        status = 200
        headers = Message()
        headers['Content-Type'] = 'application/json'

        def read(self, *args):
            pytest.fail('The list response may contain passwords and must not be read')

    class Opener:
        def open(self, req, *, timeout):
            assert req.full_url == ADDRESS + '/api/v1/files?limit=1'
            assert req.get_method() == 'GET' and timeout == 5
            assert req.get_header('Authorization') == 'Bearer private-token-fixture'
            return Response()

    monkeypatch.setattr(dropzone, 'build_opener', Opener)
    assert post(PREFIX + '/test').status_code == 303
    body = client.get('/settings/features').text
    assert 'DropZone connection verified with files:read access.' in body
    assert 'private-token-fixture' not in body
    assert post(PREFIX + '/settings', operation='save', address=ADDRESS,
                api_token='new-token-fixture', archive_password='private-password-fixture').status_code == 303
    archive = post(f'/cases/{case_id}/backup')
    assert archive.status_code == 200
    with zipfile.ZipFile(io.BytesIO(archive.data)) as zipped:
        path = next(name for name in zipped.namelist() if name.endswith('/case-data.json'))
        case_data = zipped.read(path)
        assert b'new-token-fixture' not in case_data and b'private-password-fixture' not in case_data
        assert ADDRESS.encode() not in case_data
    assert post(PREFIX, enabled='0').status_code == 303
    assert post(PREFIX + '/test').status_code == 403
    assert post(PREFIX, enabled='1').status_code == 303

    second, _ = make_user('dz-second-user', role='User')
    with app.app_context():
        other = db().execute('SELECT * FROM users WHERE id=?', (second,)).fetchone()
        assert dropzone.credential_bundle(db(), other)['token'] == ''
        assert dropzone.saved_address(db(), second) == ''
        assert dropzone.credential_bundle(db(), analyst) == {
            'token': 'new-token-fixture', 'password': 'private-password-fixture',
        }

    monkeypatch.delenv('MWS_DROPZONE_APPROVED_URLS')
    assert post(PREFIX + '/test').status_code == 303
    assert 'MWS_DROPZONE_APPROVED_URLS' in client.get('/settings/features').text
    assert post(PREFIX + '/settings', operation='remove_token').status_code == 303
    with app.app_context():
        assert dropzone.credential_bundle(db(), analyst) == {'token': '', 'password': 'private-password-fixture'}
        audit = ' '.join(row[0] for row in db().execute('SELECT action FROM audit'))
        assert not any(secret in audit for secret in ('private-token-fixture', 'new-token-fixture', 'private-password-fixture'))


@pytest.mark.parametrize(('error', 'expected'), [
    (HTTPError(ADDRESS, 401, 'secret', {}, io.BytesIO()), 'rejected the API token'),
    (HTTPError(ADDRESS, 403, 'secret', {}, io.BytesIO()), 'requires files:read'),
    (HTTPError(ADDRESS, 302, 'secret', {}, io.BytesIO()), 'returned a redirect'),
    (URLError(ssl.SSLCertVerificationError('secret')), 'TLS verification failed'),
    (URLError(OSError('secret')), 'Check network and proxy'),
    (TimeoutError('secret'), 'timed out'),
    (dropzone.TrustConfigurationError('secret'), 'certificate trust is misconfigured'),
])
def test_connection_failures_are_sanitized(monkeypatch, error, expected):
    monkeypatch.setenv('MWS_DROPZONE_APPROVED_URLS', ADDRESS)
    def broken():
        raise error

    monkeypatch.setattr(dropzone, 'build_opener', broken)
    status, message = dropzone.probe(ADDRESS, 'secret')
    assert status >= 400
    assert expected in message and 'secret' not in message


def test_dropzone_settings_refresh_login_and_atomic_failure(monkeypatch, caplog):
    other_address = 'https://other.example.test/dz'
    monkeypatch.setenv('MWS_DROPZONE_APPROVED_URLS', ADDRESS + ',' + other_address)
    monkeypatch.setitem(app.config, MASTER_KEY, 'ab' * 32)
    client, _, post = setup()
    assert post(PREFIX, enabled='1').status_code == 303
    assert post(PREFIX + '/settings', operation='save', address=ADDRESS,
                archive_password='secret-password', api_token='secret-token').status_code == 303
    assert post(PREFIX + '/settings', operation='save', address=ADDRESS,
                archive_password='', api_token='').status_code == 303
    with client.session_transaction() as session:
        session.clear()
    assert client.get('/login').status_code == 200
    with client.session_transaction() as session:
        csrf = session['csrf']
    assert client.post('/login', data={'csrf': csrf, 'username': 'ioc-user',
                                      'password': 'password-long-123'}).status_code == 302
    page = client.get('/settings/features')
    with client.session_transaction() as session:
        csrf = session['csrf']
    assert f'value="{ADDRESS}"' in page.text
    assert 'id="dropzone-password-status">Configured<' in page.text
    assert 'id="dropzone-token-status">Configured<' in page.text
    assert 'secret-password' not in page.text and 'secret-token' not in page.text

    import os
    import subprocess
    import sys
    from app import ROOT

    subprocess.run([sys.executable, '-c', '''
from app import app, db
from dropzone import public_settings
with app.app_context():
    user = db().execute("SELECT * FROM users WHERE username='ioc-user'").fetchone()
    settings = public_settings(db(), user)
    assert settings['address'] == 'https://dropzone.example.test/dz'
    assert settings['enabled'] and settings['configured'] and settings['archive_password_configured']
'''], check=True, capture_output=True, timeout=15, env={
        **os.environ, 'MARE_DATA_DIR': str(ROOT), MASTER_KEY: 'ab' * 32,
    })

    with app.app_context(), db() as connection:
        connection.execute("""
            CREATE TRIGGER deny_dropzone_save BEFORE INSERT ON user_feature_credentials
            WHEN NEW.feature_key='dropzone'
            BEGIN SELECT RAISE(ABORT,'simulated write failure'); END
        """)
    try:
        response = client.post(PREFIX + '/settings', data={
            'csrf': csrf, 'operation': 'save', 'address': other_address,
            'api_token': 'replacement-token', 'archive_password': 'replacement-password',
        }, follow_redirects=True)
        assert 'could not be saved' in response.text
        assert 'DropZone configuration saved.' not in response.text
        assert f'value="{ADDRESS}"' in response.text
        assert 'IntegrityError' in caplog.text
        assert 'replacement-token' not in caplog.text and 'replacement-password' not in caplog.text
    finally:
        with app.app_context(), db() as connection:
            connection.execute('DROP TRIGGER deny_dropzone_save')
    with app.app_context():
        user = db().execute("SELECT * FROM users WHERE username='ioc-user'").fetchone()
        assert dropzone.credential_bundle(db(), user) == {'token': 'secret-token', 'password': 'secret-password'}


def test_existing_virus_total_results_are_available_without_reassessment(monkeypatch):
    import json
    import vt_assessment

    monkeypatch.setenv('MWS_DROPZONE_APPROVED_URLS', ADDRESS)
    monkeypatch.setitem(app.config, MASTER_KEY, 'ab' * 32)
    monkeypatch.setattr(vt_assessment, 'build_opener', lambda: pytest.fail('No external lookup is needed'))
    client, case_id, post = setup()
    case_page = f'/cases/{case_id}?tab=indicators'
    endpoint = f'/cases/{case_id}/indicators'
    assert 'id="dropzone-submit"' not in client.get(case_page).text
    sha256 = 'a' * 64
    md5 = 'b' * 32
    rows = [['sha256', sha256, ''], ['filename|md5', 'test.exe|' + md5, '']]
    saved = post(endpoint, rows=json.dumps(rows), revision='0').json
    identifiers = [meta['id'] for meta in saved['sections'][0]['row_meta']]
    with app.app_context(), db() as connection:
        connection.executemany("""
            INSERT INTO vt_indicator_reports(case_id,indicator_id,observable,report,assessed,actor)
            VALUES(?,?,?,?,?,?)
        """, [(case_id, identifier, json.dumps(['files', value]),
                'https://www.virustotal.com/gui/file/' + sha256, '2026-01-01T00:00:00Z', 'analyst')
               for identifier, value in zip(identifiers, (sha256, md5))])
    assert post(PREFIX, enabled='1').status_code == 303
    incomplete = client.get(case_page).text
    assert 'aria-controls="dropzone-selection" disabled' in incomplete
    assert 'Save an approved DropZone address' in incomplete
    assert post(PREFIX + '/settings', operation='save', address=ADDRESS, api_token='fixture-token').status_code == 303
    complete = client.get(case_page).text
    assert 'id="dropzone-confirm-submit" type="button" disabled' in complete
    state = client.get(f'/cases/{case_id}/dropzone/jobs').json
    assert state['reason'] and state['jobs'] == []
    assert 'archive verification service' not in complete
    reports = client.get(endpoint + '/vt-reports').json['integrations']
    assert all(reports[identifier]['status'] == 'found' and reports[identifier]['sha256'] == sha256
               for identifier in identifiers)
    saved['sections'][0]['rows'][1][1] = 'other.exe|' + 'c' * 32
    assert post(endpoint, sections=json.dumps(saved['sections']), revision=str(saved['revision'])).status_code == 200
    reports = client.get(endpoint + '/vt-reports').json['integrations']
    assert reports[identifiers[0]]['status'] == 'found'
    assert reports[identifiers[1]]['status'] == 'not_assessed'


def test_missing_configuration_rejects_save_without_persisting(monkeypatch):
    monkeypatch.delenv('MWS_DROPZONE_APPROVED_URLS', raising=False)
    monkeypatch.setitem(app.config, MASTER_KEY, 'ab' * 32)
    client, _, post = setup()
    assert post(PREFIX, enabled='1').status_code == 303
    response = post(PREFIX + '/settings', operation='save', address=ADDRESS,
                    api_token='fixture-token')
    assert response.status_code == 303
    page = client.get('/settings/features')
    assert 'MWS_DROPZONE_APPROVED_URLS' in page.text
    assert 'DropZone configuration saved.' not in page.text

    monkeypatch.setenv('MWS_DROPZONE_APPROVED_URLS', ADDRESS)
    monkeypatch.setitem(app.config, MASTER_KEY, None)
    assert post(PREFIX + '/settings', operation='save', address=ADDRESS,
                api_token='fixture-token').status_code == 303
    page = client.get('/settings/features')
    assert 'Credential encryption is unavailable' in page.text
    assert 'DropZone configuration saved.' not in page.text
    with app.app_context():
        assert not db().execute('SELECT 1 FROM dropzone_user_settings').fetchone()
        assert not db().execute("SELECT 1 FROM user_feature_credentials WHERE feature_key='dropzone'").fetchone()


def test_connection_json_reports_status_without_clearing_saved_token(monkeypatch):
    monkeypatch.setenv('MWS_DROPZONE_APPROVED_URLS', ADDRESS)
    monkeypatch.setitem(app.config, MASTER_KEY, 'ab' * 32)
    client, _, post = setup()
    assert post(PREFIX, enabled='1').status_code == 303

    def connection_test():
        return client.post(PREFIX + '/test', data={'csrf': 'ioc-token'},
                           headers={'Accept': 'application/json'})

    incomplete = connection_test()
    assert incomplete.status_code == 422
    assert 'Save an approved' in incomplete.json['message']
    assert incomplete.json['ok'] is False

    assert post(PREFIX + '/settings', operation='save', address=ADDRESS,
                api_token='fixture-secret').status_code == 303
    monkeypatch.setattr(dropzone, 'probe', lambda *_: (401, 'DropZone rejected the API token.'))
    failure = connection_test()
    assert failure.status_code == 401 and failure.json['ok'] is False
    assert 'rejected' in failure.json['message']
    assert 'fixture-secret' not in failure.text

    def unexpected(*args):
        raise RuntimeError('private-error-details')

    monkeypatch.setattr(dropzone, 'probe', unexpected)
    failure = connection_test()
    assert failure.status_code == 500 and failure.json['ok'] is False
    assert 'could not finish' in failure.json['message']
    assert 'private-error-details' not in failure.text

    def success(address, token):
        assert address == ADDRESS and token == 'fixture-secret'
        return 200, 'DropZone connection verified.'

    monkeypatch.setattr(dropzone, 'probe', success)
    response = connection_test()
    assert response.status_code == 200 and response.json['ok'] is True
    assert response.headers['Cache-Control'] == 'no-store'


def test_dropzone_http_off_by_default_with_actionable_errors(monkeypatch):
    local = 'http://localhost:5000/dz'
    monkeypatch.delenv('MWS_DROPZONE_ALLOW_LOCAL_HTTP', raising=False)
    monkeypatch.setenv('MWS_DROPZONE_APPROVED_URLS', f'{ADDRESS},{local}')
    assert dropzone.approved_destination(ADDRESS) == ADDRESS
    with pytest.raises(ValueError, match='HTTP is disabled'):
        dropzone.approved_destination(local)
    for entered, message in [
        ('localhost:5000', 'Include a URL scheme'),
        ('https://user:password@localhost:5000', 'Remove embedded credentials'),
        ('https://localhost:65536', 'valid DropZone host and port'),
        ('https://[::1]junk:5000', 'valid HTTP or HTTPS DropZone'),
        ('https://localhost:5000', 'not approved'),
    ]:
        with pytest.raises(ValueError, match=message):
            dropzone.approved_destination(entered)


@pytest.mark.parametrize(('address', 'target', 'host_header'), [
    ('http://localhost:5000/dz', 'http://127.0.0.1:5000/dz', 'localhost:5000'),
    ('http://127.0.0.1:5000/dz', 'http://127.0.0.1:5000/dz', None),
    ('http://[::1]:5000/dz', 'http://[::1]:5000/dz', None),
])
def test_allowed_http_uses_direct_loopback_and_approved_prefix(monkeypatch, address, target, host_header):
    monkeypatch.setenv('MWS_DROPZONE_ALLOW_LOCAL_HTTP', 'true')
    monkeypatch.setenv('MWS_DROPZONE_APPROVED_URLS', address)
    monkeypatch.setenv('HTTP_PROXY', 'http://proxy.example.test:8080')
    monkeypatch.setattr(dropzone, 'build_opener', lambda: pytest.fail('Loopback HTTP must not use the HTTPS opener'))
    assert dropzone.approved_destination(address + '/') == address

    class Response(io.BytesIO):
        status = 200
        headers = Message()
        headers['Content-Type'] = 'application/json'

    class DirectOpener:
        def open(self, req, *, timeout):
            assert req.full_url == target + '/api/v1/files?limit=1'
            assert req.get_header('Host') == host_header
            assert req.get_header('Authorization') == 'Bearer fixture'
            assert timeout == 5
            return Response()

    monkeypatch.setattr(dropzone, 'build_local_http_opener', DirectOpener)
    assert dropzone.probe(address, 'fixture')[0] == 200
    assert dropzone.probe(address + '/unapproved', 'fixture')[0] == 422


@pytest.mark.parametrize('address', [
    'http://example.test:5000', 'http://192.168.0.2:5000',
    'http://[2001:db8::1]:5000', 'http://localhost.example.test:5000',
    'http://2130706433:5000',
])
def test_remote_http_rejected_even_with_opt_in(monkeypatch, address):
    monkeypatch.setenv('MWS_DROPZONE_ALLOW_LOCAL_HTTP', 'true')
    monkeypatch.setenv('MWS_DROPZONE_APPROVED_URLS', address)
    with pytest.raises(ValueError, match='only for loopback'):
        dropzone.approved_destination(address)
    monkeypatch.setattr(dropzone, 'build_local_http_opener', lambda: pytest.fail('No request allowed'))
    assert dropzone.probe(address, 'fixture')[0] == 422


def test_local_http_opener_ignores_environment_proxy_and_redirects(monkeypatch):
    from urllib.request import ProxyHandler
    from integration_http import NoRedirect, build_local_http_opener

    monkeypatch.setenv('http_proxy', 'http://proxy.example.test:8080')
    handlers = build_local_http_opener().handlers
    assert not any(isinstance(handler, ProxyHandler) and handler.proxies for handler in handlers)
    redirect_handler = next(handler for handler in handlers if isinstance(handler, NoRedirect))
    assert redirect_handler.redirect_request(None, None, 302, '', {}, 'http://example.test') is None


def test_rejected_http_replacement_keeps_saved_https_configuration(monkeypatch):
    monkeypatch.delenv('MWS_DROPZONE_ALLOW_LOCAL_HTTP', raising=False)
    monkeypatch.setenv('MWS_DROPZONE_APPROVED_URLS', ADDRESS)
    monkeypatch.setitem(app.config, MASTER_KEY, 'ab' * 32)
    client, _, post = setup()
    assert post(PREFIX, enabled='1').status_code == 303
    assert post(PREFIX + '/settings', operation='save', address=ADDRESS, api_token='fixture-token').status_code == 303
    client.get('/settings/features')
    rejected = post(PREFIX + '/settings', operation='save', address='http://localhost:5000',
                    api_token='replacement-token')
    assert rejected.status_code == 303
    page = client.get('/settings/features').text
    assert 'HTTP is disabled for DropZone' in page
    assert f'value="{ADDRESS}"' in page
    assert 'DropZone configuration saved.' not in page
    assert 'replacement-token' not in page


def test_local_http_settings_save_and_connection_check(monkeypatch):
    address = 'http://127.0.0.1:5000/dz'
    monkeypatch.setenv('MWS_DROPZONE_ALLOW_LOCAL_HTTP', 'true')
    monkeypatch.setenv('MWS_DROPZONE_APPROVED_URLS', address)
    monkeypatch.setitem(app.config, MASTER_KEY, 'ab' * 32)
    client, _, post = setup()
    assert post(PREFIX, enabled='1').status_code == 303
    assert post(PREFIX + '/settings', operation='save', address=address,
                api_token='fixture-token').status_code == 303
    page = client.get('/settings/features').text
    assert f'value="{address}"' in page and 'DropZone configuration saved.' in page

    class Response(io.BytesIO):
        status = 200
        headers = Message()
        headers['Content-Type'] = 'application/json'

    class Opener:
        def open(self, req, *, timeout):
            assert req.full_url == address + '/api/v1/files?limit=1'
            assert req.get_header('Authorization') == 'Bearer fixture-token'
            return Response()

    monkeypatch.setattr(dropzone, 'build_local_http_opener', Opener)
    response = client.post(PREFIX + '/test', data={'csrf': 'ioc-token'},
                           headers={'Accept': 'application/json'})
    assert response.status_code == 200 and response.json['ok']
    monkeypatch.setenv('MWS_DROPZONE_ALLOW_LOCAL_HTTP', 'false')
    response = client.post(PREFIX + '/test', data={'csrf': 'ioc-token'},
                           headers={'Accept': 'application/json'})
    assert response.status_code == 422 and 'HTTP is disabled' in response.json['message']
    assert f'value="{address}"' in client.get('/settings/features').text
