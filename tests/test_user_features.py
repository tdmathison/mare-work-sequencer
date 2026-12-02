import base64
import io
from urllib.error import HTTPError

import pytest

from app import app, db
from test_api import make_user
from test_indicators import setup
from test_vt_assessment import save_feature
from user_features import CredentialError, MASTER_KEY, credential
import vt_assessment

FEATURE = '/account/features/virustotal'
SECRET = 'private-test-credential'


def test_private_feature_storage_and_lifecycle(monkeypatch):
    monkeypatch.setenv('VT_API_KEY', 'obsolete-global-key')
    monkeypatch.setitem(app.config, MASTER_KEY, 'ab' * 32)
    client, cid, post = setup()
    path = f'/cases/{cid}/indicators/vt-assessment'
    account = '/settings/features'
    response = client.get(account)
    assert response.headers['Cache-Control'] == 'no-store'
    assert b'Not configured' in response.data
    assert b'id="vt-assessment-open"' not in client.get(f'/cases/{cid}').data
    assert client.get(path).status_code == 403
    assert post(path).status_code == 403
    assert client.post(FEATURE, data={'enabled': '1'}).status_code == 403
    assert post(FEATURE + '/credential', operation='save', api_key=SECRET).status_code == 403
    with app.app_context(), db() as connection:
        connection.execute("UPDATE cases SET tlp='TLP:CLEAR' WHERE id=?", (cid,))
    assert post(FEATURE, enabled='1').status_code == 303
    assert 'Save your personal' in client.get(path).json['disabled_reason']
    assert post(path).status_code == 403

    save_feature(post, SECRET)
    response = client.get(account)
    assert b'type="password" name="api_key"' in response.data
    assert b'Configured' in response.data
    assert SECRET.encode() not in response.data
    assert b'id="vt-assessment-open"' in client.get(f'/cases/{cid}').data

    second, headers = make_user('another-analyst', role='User')
    with app.app_context(), db() as connection:
        owner = connection.execute("SELECT * FROM users WHERE username='ioc-user'").fetchone()
        original = connection.execute('SELECT ciphertext FROM user_feature_credentials').fetchone()[0]
        assert isinstance(original, bytes) and SECRET.encode() not in original
        assert credential(connection, owner) == SECRET
        other = connection.execute('SELECT * FROM users WHERE id=?', (second,)).fetchone()
        with pytest.raises(CredentialError, match='Save your personal'):
            credential(connection, other)
    api_path = '/api/v1' + path
    assert client.get(api_path, headers=headers).status_code == 403

    assert post(FEATURE + '/credential', operation='save', api_key='').status_code == 303
    assert post(FEATURE, enabled='0').status_code == 303
    assert client.get(path).status_code == 403
    assert client.get(f'/cases/{cid}/indicators/vt-reports').status_code == 200
    assert post(FEATURE + '/test').status_code == 403
    with app.app_context():
        assert db().execute('SELECT ciphertext FROM user_feature_credentials').fetchone()[0] == original

    assert post(FEATURE, enabled='1').status_code == 303
    assert post(FEATURE + '/credential', operation='save', api_key='replacement').status_code == 303
    with app.app_context():
        assert credential(db(), owner) == 'replacement'
    assert post(FEATURE + '/credential', operation='remove').status_code == 303
    assert b'Not configured' in client.get(account).data
    save_feature(post, SECRET)
    with app.app_context(), db() as connection:
        connection.execute('DELETE FROM users WHERE id=?', (owner['id'],))
        assert not connection.execute('SELECT 1 FROM user_feature_credentials').fetchone()
        assert not connection.execute('SELECT 1 FROM user_feature_settings').fetchone()


def test_key_unavailable_and_rotation(monkeypatch):
    monkeypatch.setitem(app.config, MASTER_KEY, None)
    client, cid, post = setup()
    save_feature(post, SECRET)
    assert MASTER_KEY.encode() in client.get('/settings/features').data
    with app.app_context(), db() as connection:
        assert not connection.execute('SELECT 1 FROM user_feature_credentials').fetchone()
        connection.execute("UPDATE cases SET tlp='TLP:CLEAR' WHERE id=?", (cid,))
    monkeypatch.setitem(app.config, MASTER_KEY, 'ab' * 32)
    save_feature(post, SECRET)
    monkeypatch.setitem(app.config, MASTER_KEY, 'cd' * 32)
    path = f'/cases/{cid}/indicators/vt-assessment'
    assert 'could not be decrypted' in client.get(path).json['disabled_reason']
    assert post(path).status_code == 403
    monkeypatch.setitem(app.config, MASTER_KEY, 'ab' * 32)
    monkeypatch.setenv('MWS_NEW_CREDENTIAL_ENCRYPTION_KEY', base64.urlsafe_b64encode(bytes.fromhex('cd' * 32)).decode())
    result = app.test_cli_runner().invoke(args=['rotate-credential-key'])
    assert result.exit_code == 0, result.output
    assert SECRET not in result.output
    monkeypatch.setitem(app.config, MASTER_KEY, 'cd' * 32)
    with app.app_context():
        owner = db().execute("SELECT * FROM users WHERE username='ioc-user'").fetchone()
        assert credential(db(), owner) == SECRET


@pytest.mark.parametrize(('failure', 'message'), [
    (401, b'rejected the configured API key'),
    (403, b'does not have permission'),
    (404, b'requested resource was not found'),
    (429, b'rate limit exceeded'),
    (500, b'returned a service error'),
    (503, b'returned a service error'),
    (OSError(), b'Could not establish a network connection'),
    (None, b'accepted the API key'),
])
def test_connection_uses_saved_credential_and_sanitizes_response(monkeypatch, failure, message):
    monkeypatch.setitem(app.config, MASTER_KEY, 'ab' * 32)
    client, _, post = setup()
    save_feature(post, SECRET)
    calls = []

    class Provider:
        def open(self, request, *, timeout):
            assert request.get_header('X-apikey') == SECRET
            assert request.get_method() == 'GET'
            assert request.full_url.endswith('/domains/example.com')
            assert timeout == 5
            calls.append(request.full_url)
            if isinstance(failure, OSError):
                raise failure
            if failure:
                raise HTTPError(request.full_url, failure, SECRET, {}, io.BytesIO(SECRET.encode()))
            return io.BytesIO(b'{"data":{"attributes":{}}}')

    monkeypatch.setattr(vt_assessment, 'build_opener', lambda *_: Provider())
    response = post(FEATURE + '/test')
    assert response.status_code == 303
    body = client.get('/settings/features').data
    assert message in body and SECRET.encode() not in body
    assert post(FEATURE + '/test').status_code == 303
    assert len(calls) == 1


def test_key_encodings_and_startup_logging(monkeypatch, caplog):
    from user_features import decode_master_key, log_encryption_startup, seal, unseal

    raw = bytes(range(32))
    encoded = base64.urlsafe_b64encode(raw).decode()
    assert decode_master_key(encoded) == decode_master_key(raw.hex())
    ciphertext = seal(decode_master_key(raw.hex()), 'account', 'feature', SECRET)
    assert unseal(decode_master_key(encoded), 'account', 'feature', ciphertext) == SECRET

    for value, expected in [
        (None, 'configuration absent'),
        ('invalid-fixture-key', 'detected but invalid'),
        (encoded, 'service initialized'),
    ]:
        caplog.clear()
        monkeypatch.setitem(app.config, MASTER_KEY, value)
        log_encryption_startup(app)
        assert expected in caplog.text
        assert not value or value not in caplog.text
    for value in ('a' * 44, 'a' * 43 + '==', 'a' * 43 + '=', ' ' + encoded):
        with pytest.raises(CredentialError):
            decode_master_key(value)


def test_flask_env_file_restart_preserves_credentials_and_worker_access(tmp_path):
    import os
    import secrets
    import subprocess
    import sys
    from pathlib import Path

    repository = Path(__file__).resolve().parents[1]
    settings = tmp_path / 'mws.env'
    settings.touch(mode=0o600)
    settings.write_text(
        f'MARE_DATA_DIR={tmp_path / "instance"}\n'
        f'{MASTER_KEY}={base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()}\n'
        'MWS_VT_REQUEST_INTERVAL=1\n'
    )
    environment = {key: value for key, value in os.environ.items()
                   if key not in (MASTER_KEY, 'MARE_DATA_DIR', 'MARE_SECRET_KEY', 'MWS_BASE_PATH',
                                  'FLASK_SKIP_DOTENV', 'FLASK_ENV_FILE')}

    environment["PYTHONPATH"] = str(repository)

    def shell(script):
        result = subprocess.run(
            [sys.executable, '-m', 'flask', '--env-file', str(settings), '--app', 'app', 'shell'],
            cwd=tmp_path, env=environment, input=f'exec({script!r})\n',
            capture_output=True, text=True, timeout=25,
        )
        assert result.returncode == 0
        assert 'AES-256-GCM service initialized' in result.stderr
        assert 'CHECKS_PASSED' in result.stdout
        assert 'fixture-provider-secret' not in result.stdout + result.stderr

    setup_script = """
from app import app, db, ensure_package
from user_features import MASTER_KEY
from werkzeug.security import generate_password_hash
assert len(app.config[MASTER_KEY]) == 44
with app.app_context(), db() as connection:
    uid = connection.execute("INSERT INTO users(username,password,role,forced) VALUES(?,?,?,0)",
                             ('restart-analyst', generate_password_hash('fixture-login-password'), 'User')).lastrowid
    cid = connection.execute("INSERT INTO cases(number,name,created,stage,tlp) VALUES('RESTART','Restart case','2026',1,'TLP:CLEAR')").lastrowid
    ensure_package(cid)
"""
    authenticate = """
from app import app, db
client = app.test_client()
assert client.get('/login').status_code == 200
with client.session_transaction() as session:
    csrf = session['csrf']
assert client.post('/login', data={'csrf': csrf, 'username': 'restart-analyst',
                                  'password': 'fixture-login-password'}).status_code == 302
with client.session_transaction() as session:
    csrf = session['csrf']
def post(url, **kwargs):
    return client.post(url, data={'csrf': csrf, **kwargs})
"""
    shell(setup_script + authenticate + """
assert b'Credential encryption is unavailable' not in client.get('/settings/features').data
assert post('/account/features/virustotal', enabled='1').status_code == 303
assert post('/account/features/virustotal/credential', operation='save', api_key='fixture-provider-secret').status_code == 303
assert b'fixture-provider-secret' not in client.get('/settings/features').data
assert post('/cases/1/indicators', revision='0', rows=__import__('json').dumps([['sha256', 'a' * 64, '']])).status_code == 200
with app.app_context():
    value = db().execute('SELECT ciphertext FROM user_feature_credentials').fetchone()[0]
    assert isinstance(value, bytes) and b'fixture-provider-secret' not in value
print('CHECKS_PASSED')
""")
    shell(authenticate + """
import io
import time
import vt_assessment
from user_features import credential
with app.app_context():
    user = db().execute("SELECT * FROM users WHERE username='restart-analyst'").fetchone()
    assert credential(db(), user) == 'fixture-provider-secret'
class Provider:
    def open(self, request, *, timeout):
        if request.get_header('X-apikey') != 'fixture-provider-secret':
            raise RuntimeError('Unexpected worker credential')
        return io.BytesIO(__import__('json').dumps({'data': {'id': 'a' * 64, 'attributes': {}}}).encode())
vt_assessment.build_opener = lambda *_: Provider()
path = '/cases/1/indicators/vt-assessment'
assert client.get(path).json['disabled_reason'] is None
assert post(path).status_code == 202
for attempt in range(100):
    result = client.get(path).json['assessment']
    if result['status'] == 'completed':
        break
    time.sleep(.03)
assert result['status'] == 'completed' and result['matches'] == 1
from urllib.error import HTTPError
class MissingFile:
    def open(self, request, *, timeout):
        raise HTTPError(request.full_url, 404, 'fixture', {}, io.BytesIO())
vt_assessment.build_opener = lambda: MissingFile()
assert post(path).status_code == 202
for attempt in range(100):
    job = client.get(path).json['assessment']
    if job['status'] == 'completed':
        break
    time.sleep(.03)
assert job['unique_not_found'] == 1
print('CHECKS_PASSED')
""")
    shell(authenticate + """
rows = client.get('/cases/1/indicators/vt-reports').json['integrations']
record, = rows.values()
assert record['status'] == 'not_found'
assert record['sha256'] == 'a' * 64
print('CHECKS_PASSED')
""")


def test_connection_tests_are_isolated_per_user(monkeypatch):
    import fcntl

    monkeypatch.setitem(app.config, MASTER_KEY, 'ab' * 32)
    client, _, post = setup()
    save_feature(post, 'first-fixture-key')
    with client.session_transaction() as session:
        first = session['uid']
    called = []

    class Provider:
        def open(self, request, *, timeout):
            called.append(request.get_header('X-apikey'))
            return io.BytesIO(b'{"data":{"attributes":{}}}')

    monkeypatch.setattr(vt_assessment, 'build_opener', Provider)
    directory = app.extensions['backup_workspace'].directory
    with (directory / f'vt-connection-{first}.lock').open('a') as pending:
        fcntl.flock(pending, fcntl.LOCK_EX)
        assert post(FEATURE + '/test').status_code == 303
        assert b'already in progress' in client.get('/settings/features').data
        assert called == []
    assert post(FEATURE + '/test').status_code == 303

    second, _ = make_user('other-vt-analyst', role='User')
    with client.session_transaction() as session:
        session.update(uid=second, version=1)
    save_feature(post, 'second-fixture-key')
    assert post(FEATURE + '/test').status_code == 303
    assert called == ['first-fixture-key', 'second-fixture-key']
