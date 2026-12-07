import io
import json
import os
import ssl
import sys
import subprocess
import zipfile
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from uuid import UUID

import pytest

import dropzone_client
from app import app, db, run
from base_path import MountMiddleware
from case_tlp import METADATA as TLP_DESIGNATIONS
from dropzone import validate_associations
from sync_helpers import apply_preview, other_destination
from test_indicators import setup
from vt_assessment import record_attempt, snapshot

ORIGIN = 'https://dropzone.example.test'
JOB = 'e4eaaaf2-d142-41d1-9b05-a5f784f1703b'
FILE = 'd53c4d2b-6ec4-4370-9807-ce29ac1539be'
TOKEN = 'dz_mock_fixture'
DIGESTS = ('a' * 32, 'b' * 40, 'c' * 64)
STAMP = '2026-11-02T18:00:00+00:00'
SETTINGS = '/account/features/dropzone'


class Response(io.BytesIO):
    def __init__(self, data, code):
        super().__init__(json.dumps(data).encode())
        self.code = code
        self.headers = Message()
        self.headers['Content-Type'] = 'application/json'
        self.fp = None


class DropZone:
    def __init__(self):
        self.calls = []
        self.probe = (404, {'detail': {'code': 'job_not_found', 'message': 'Acquisition job not found.'}})
        self.submit = 'pending'
        self.poll = 'completed'

    def open(self, request, *, timeout):
        parsed = urlsplit(request.full_url)
        path = parsed.path
        method = request.get_method()
        payload = json.loads(request.data) if request.data else None
        self.calls.append((method, path, request.get_header('Authorization'), payload))
        if path.startswith(dropzone_client.ACQUISITIONS) and not path.endswith('/' + JOB):
            assert method == 'GET' and payload is None
            if isinstance(self.probe, Exception):
                raise self.probe
            status, body = self.probe
        else:
            status, state = (202, self.submit) if method == 'POST' else (200, self.poll)
            if method == 'POST':
                with app.app_context():
                    assert db().execute("SELECT state FROM dropzone_requests ORDER BY rowid DESC LIMIT 1").fetchone()[0] == 'uncertain'
                if isinstance(state, Exception):
                    raise state
                if isinstance(state, tuple):
                    status, body = state
                    return self.response(request, status, body)
                assert path == '/api/v1/files/acquire'
                assert payload == {'provider': 'virustotal', 'file_hash': DIGESTS[0]}
            else:
                assert path == dropzone_client.ACQUISITIONS + JOB
            body = {'id': JOB, 'status': state, 'status_url': f'{parsed.scheme}://{parsed.netloc}' + dropzone_client.ACQUISITIONS + JOB,
                    'provider': 'virustotal', 'hash_type': 'md5', 'requested_hash': DIGESTS[0],
                    'error': {'code': 'quota_exhausted', 'message': 'private provider body'} if state == 'failed' else None,
                    'file': {'id': FILE, 'md5': DIGESTS[0], 'download_url': 'https://elsewhere.test/private'}
                    if state == 'completed' else None}
        return self.response(request, status, body)

    @staticmethod
    def response(request, code, body):
        response = Response(body, code)
        if code >= 400:
            raise HTTPError(request.full_url, code, 'mock', response.headers, response)
        return response


@pytest.fixture
def workflow(monkeypatch):
    server = DropZone()
    monkeypatch.setattr(dropzone_client, 'build_opener', lambda: server)
    monkeypatch.setitem(app.config, 'MWS_CREDENTIAL_ENCRYPTION_KEY', 'aa' * 32)
    monkeypatch.setenv('MWS_DROPZONE_DESTINATIONS', ORIGIN + '=TLP:AMBER')
    client, cid, post = setup()
    base = f'/cases/{cid}/indicators'
    saved = post(base, revision='0', rows=json.dumps([
        ['MD5', DIGESTS[0].upper(), ''], ['filename|sha1', 'harmless.txt|' + DIGESTS[1].upper(), ''],
        ['sha256', DIGESTS[2], ''], ['domain', 'example.test', ''],
    ])).json
    with app.app_context(), db():
        for entry, key, _ in snapshot(saved['sections']):
            if key and key[1] in DIGESTS[:2]:
                state = 'match' if key[1] == DIGESTS[0] else 'not_found'
                report = {'state': state}
                if state == 'match':
                    report['report'] = 'https://www.virustotal.com/gui/file/' + DIGESTS[2]
                record_attempt(db(), cid, entry, key, report, STAMP, 'ioc-user')
    return server, client, cid, post, base + '/dropzone'


def configure(post, token=TOKEN, enabled='1'):
    return post(SETTINGS, operation='save', enabled=enabled, origin=ORIGIN, api_token=token)


def submit(client, post, path):
    row = client.get(path).json['rows'][0]
    return post(path, confirmed='1', tlp='TLP:AMBER', origin=ORIGIN,
                indicator_id=row['indicator_id'], digest=row['digest'])


def test_settings_and_read_only_probe(workflow):
    server, client, _, post, _ = workflow
    assert post(SETTINGS + '/test', origin='http://dropzone.example.test', api_token=TOKEN).status_code == 400
    assert not server.calls
    assert post(SETTINGS + '/test', origin=ORIGIN, api_token=TOKEN).json['verified'] is None
    assert b'Token not configured' in client.get('/settings/features').data
    assert configure(post).status_code == 303
    with app.app_context():
        encrypted = db().execute('SELECT ciphertext FROM user_feature_credentials').fetchone()[0]
        assert TOKEN.encode() not in encrypted
    assert configure(post, token='').status_code == 303
    assert post(SETTINGS + '/test').json['verified']
    assert server.calls[-1][2] == 'Bearer ' + TOKEN
    assert TOKEN.encode() not in client.get('/settings/features').data
    assert post(SETTINGS + '/test', origin=ORIGIN, api_token='dz_unsaved').json['verified'] is None
    assert post(SETTINGS + '/test').json['verified']
    assert server.calls[-1][2] == 'Bearer ' + TOKEN
    for status, body, message in [
        (401, {'detail': {'code': 'authentication_required', 'message': TOKEN}}, 'authentication required'),
        (403, {'detail': {'code': 'permission_denied'}}, 'permission denied'),
        (404, {'detail': 'Not Found'}, 'unsupported api'),
    ]:
        server.probe = status, body
        result = post(SETTINGS + '/test')
        assert result.status_code == 400 and message in result.json['message'].lower()
        assert TOKEN.encode() not in result.data
    assert {call[0] for call in server.calls} == {'GET'}
    assert post(SETTINGS, operation='remove').status_code == 303
    assert b'Token not configured' in client.get('/settings/features').data


def test_confirmation_backup_edit_and_disable(workflow):
    server, client, cid, post, path = workflow
    status = client.get(path).json
    assert [row['algorithm'] for row in status['rows']] == ['md5', 'sha1', 'sha256']
    assert [row['digest'] for row in status['rows']] == list(DIGESTS)
    assert [row['vt'] for row in status['rows']] == ['found', 'not_found', 'not_assessed']
    assert b'id="dz-open"' not in client.get(f'/cases/{cid}').data
    assert submit(client, post, path).status_code == 403
    assert configure(post).status_code == 303
    assert b'id="dz-open"' in client.get(f'/cases/{cid}').data
    assert post(path).status_code == 409
    run_in_app('UPDATE cases SET tlp=? WHERE id=?', ('TLP:RED', cid))
    assert submit(client, post, path).status_code == 409  # Previously reviewed TLP is stale.
    run_in_app('UPDATE cases SET tlp=? WHERE id=?', ('TLP:AMBER', cid))
    assert not server.calls
    assert submit(client, post, path).json['state'] == 'pending'
    assert submit(client, post, path).status_code == 409
    status = client.get(path).json
    assert status['rows'][0]['url'] is None
    request_id = status['pending'][0]

    other = app.test_client()
    with app.app_context():
        uid = run("INSERT INTO users(username,password,role,forced) VALUES('other-analyst','x','User',0)").lastrowid
    with other.session_transaction() as session:
        session.update(uid=uid, version=1, csrf='other')
    assert b'Token not configured' in other.get('/settings/features').data
    assert not other.get(path).json['pending']
    assert other.post(path + '/status', data={'csrf': 'other', 'request_id': request_id}).status_code == 404

    run_in_app('UPDATE cases SET stage=3 WHERE id=?', (cid,))
    assert configure(post, token='', enabled='0').status_code == 303
    assert post(path + '/status', request_id=request_id).json['state'] == 'confirmed'
    url = ORIGIN + '/admin/files/' + FILE
    assert client.get(path).json['rows'][0]['url'] == url
    assert b'id="dz-open"' not in client.get(f'/cases/{cid}').data

    archive = post(f'/cases/{cid}/backup')
    assert archive.status_code == 200
    with zipfile.ZipFile(io.BytesIO(archive.data)) as zipped:
        metadata = json.loads(zipped.read(next(name for name in zipped.namelist() if name.endswith('/case-data.json'))))
    records = metadata['dropzone_associations']
    assert records[0]['file_url'] == url and records[0]['file_id'] == FILE
    assert TOKEN not in json.dumps(metadata)
    for invalid in ('https://elsewhere.test/admin/files/' + FILE, url + '?token=secret', ORIGIN + '/d/private'):
        with pytest.raises(ValueError):
            validate_associations([{**records[0], 'file_url': invalid}], metadata['indicators']['sections'])

    other_destination()
    review = post('/import-export/import-raw', backup=(io.BytesIO(archive.data), 'backup.zip'))
    assert apply_preview(client, review, 'ioc-token').status_code == 302
    with app.app_context():
        imported = db().execute('SELECT MAX(id) FROM cases').fetchone()[0]
    assert client.get(f'/cases/{imported}/indicators/dropzone').json['rows'][0]['url'] == url
    run_in_app('UPDATE cases SET stage=1 WHERE id=?', (cid,))
    table = client.get(path.removesuffix('/dropzone')).json
    table['sections'][0]['rows'][0][1] = 'f' * 32
    saved = post(path.removesuffix('/dropzone'), revision=table['revision'], sections=json.dumps(table['sections']))
    assert saved.status_code == 200
    assert client.get(path).json['rows'][0]['url'] is None
    with app.app_context():
        assert db().execute("SELECT 1 FROM audit WHERE action LIKE 'DropZone association removed%'").fetchone()


def run_in_app(sql, params):
    with app.app_context():
        return run(sql, params)


@pytest.mark.parametrize('outcome,expected', [
    (TimeoutError(), 'uncertain'),
    ('failed', 'failed'),
    ((403, {'detail': {'code': 'permission_denied', 'message': TOKEN}}), 'rejected'),
])
def test_outcomes(workflow, outcome, expected):
    server, client, cid, post, path = workflow
    configure(post)
    server.submit = outcome
    result = submit(client, post, path)
    assert result.json['state'] == expected
    assert client.get(path).json['rows'][0]['url'] is None
    assert TOKEN.encode() not in result.data and b'private provider body' not in result.data
    if expected == 'uncertain':
        assert submit(client, post, path).status_code == 409
        archive = post(f'/cases/{cid}/backup')
        with zipfile.ZipFile(io.BytesIO(archive.data)) as zipped:
            metadata = json.loads(zipped.read(next(name for name in zipped.namelist() if name.endswith('/case-data.json'))))
        assert metadata['dropzone_unresolved_requests'][0]['state'] == 'uncertain'
        assert 'credential_version' not in json.dumps(metadata)
    assert len(server.calls) == 1


def test_mount_and_icon_contract(workflow, monkeypatch):
    _, _, cid, _, path = workflow
    mounted = app.wsgi_app
    while not isinstance(mounted, MountMiddleware):
        mounted = mounted.app
    monkeypatch.setattr(mounted, 'prefix', '/mws')
    monkeypatch.setitem(app.config, 'SESSION_COOKIE_PATH', '/mws')
    client = app.test_client()
    base = 'http://localhost/mws/'
    with client.session_transaction(base_url=base) as session:
        session.update(uid=1, version=1, csrf='mounted')
    response = client.post(SETTINGS, base_url=base, data={
        'csrf': 'mounted', 'operation': 'save', 'enabled': '1', 'origin': ORIGIN, 'api_token': TOKEN,
    })
    assert response.location == '/mws/settings/features'
    assert client.get(path, base_url=base).status_code == 200
    feature_page = client.get('/settings/features', base_url=base)
    assert b'data-test="/mws/account/features/dropzone/test"' in feature_page.data
    result = client.post(SETTINGS + '/test', base_url=base, data={'csrf': 'mounted', 'origin': ORIGIN})
    assert result.status_code == 200 and result.json['verified']
    page = client.get(f'/cases/{cid}', base_url=base).data
    assert f'data-dz-status="/mws{path}"'.encode() in page
    assert f'data-vt-reports="/mws{path.removesuffix("/dropzone")}/vt-reports"'.encode() in page

    subprocess.run(['node', '-e', """
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const make = tag => ({
  tag, dataset: {}, classList: {add() {}}, setAttribute() {},
  remove() { this.parent.icons = this.parent.icons.filter(icon => icon !== this); },
});
const cell = {
  dataset: {indicatorId: 'indicator', type: 'md5', value: 'harmless'},
  icons: [],
  querySelector: selector => cell.icons.find(icon => selector.includes('"' + icon.dataset.integration + '"')),
  prepend(icon) { icon.parent = this; this.icons.unshift(icon); },
  append(icon) { icon.parent = this; this.icons.push(icon); },
};
const events = {};
const root = {
  dataset: {dzStatus: '/mws/dz', vtReports: '/mws/vt'},
  querySelectorAll: () => [cell],
  addEventListener: (name, listener) => (events[name] ??= []).push(listener),
};
const history = {querySelector: () => ({replaceChildren() {}})};
const refresh = {addEventListener() {}};
const context = { window: {}, URL, document: {
  createElement: make,
  getElementById: id => ({
    'indicator-workspace': root, 'dz-refresh': refresh,
    'dz-history': history, 'dz-feedback': {},
  })[id] || null,
}};
const urls = {vt: 'https://www.virustotal.com/gui/file/' + 'a'.repeat(64),
              dz: 'https://dropzone.example.test/admin/files/example'};
let dropzoneState = 'confirmed';
context.fetch = async path => ({
  ok: true,
  json: async () => path.endsWith('/vt') ? {
    integrations: {indicator: {type: 'md5', value: 'harmless', status: 'found', url: urls.vt}},
  } : {
    rows: [{indicator_id: 'indicator', type: 'md5', value: 'harmless',
            state: dropzoneState, url: dropzoneState === 'confirmed' ? urls.dz : null}],
    pending: [], history: [],
  },
});
vm.createContext(context);
for (const name of ['integration-icon', 'vt-assessment', 'dropzone'])
  vm.runInContext(fs.readFileSync('static/' + name + '.js', 'utf8'), context);
async function verify() {
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(cell.icons.map(icon => icon.dataset.integration), ['vt', 'dz']);
  for (const icon of cell.icons) {
    assert.equal(icon.tag, 'a');
    assert.equal(icon.href, urls[icon.dataset.integration]);
    assert.equal(icon.target, '_blank');
    assert.equal(icon.rel, 'noopener noreferrer');
  }
  for (const state of ['pending', 'failed']) {
    cell.icons.find(icon => icon.dataset.integration === 'dz').remove();
    dropzoneState = state;
    await events['vt-integrations-updated'][0]();
    const icon = cell.icons[1];
    assert.equal(icon.tag, 'span');
    assert.equal(icon.dataset.status, state);
    assert.equal(icon.href, undefined);
  }
}
verify().catch(error => { console.error(error); process.exitCode = 1; });
"""], cwd=Path(__file__).resolve().parents[1], check=True)


def test_job_metadata_requires_authoritative_hash_and_destination():
    origin = ORIGIN
    digest = DIGESTS[0]
    valid = {
        'id': JOB, 'provider': 'virustotal', 'hash_type': 'md5', 'requested_hash': digest,
        'status': 'completed', 'status_url': origin + dropzone_client.ACQUISITIONS + JOB,
        'file': {'id': FILE, 'md5': digest, 'download_url': origin + '/ignored'},
    }
    assert dropzone_client.job_metadata(valid, origin, 'md5', digest) == (JOB, 'confirmed', FILE, None)
    for change in [
        {'status_url': valid['status_url'] + '?secret=hidden'},
        {'status_url': valid['status_url'].replace(origin, 'https://unexpected.example.test')},
        {'file': {'id': FILE, 'md5': 'f' * 32}},
        {'file': None},
        {'requested_hash': 'f' * 32},
    ]:
        with pytest.raises(ValueError):
            dropzone_client.job_metadata({**valid, **change}, origin, 'md5', digest)
    removed = {**valid, 'file': None, 'error': {'code': 'file_deleted'}}
    assert dropzone_client.job_metadata(removed, origin, 'md5', digest) == (JOB, 'failed', None, 'file_deleted')


def test_save_and_continue_failure_draft_replacement_and_restart(workflow):
    server, client, _, post, _ = workflow
    page = client.get('/settings/features').data
    assert b'<input type="hidden" name="operation" value="save">' in page
    assert b'vt-connection.js?v=dropzone-settings-http' in page
    failure = post(
        SETTINGS, operation='save', enabled='1', origin='https://unapproved.example.test', api_token=TOKEN,
    )
    assert failure.status_code == 400
    assert b'https://unapproved.example.test' in failure.data
    assert b'administrator' in failure.data
    assert TOKEN.encode() not in failure.data
    assert b'Token not configured' in client.get('/settings/features').data

    saved = post(SETTINGS, operation='save', enabled='1', origin=ORIGIN, api_token=TOKEN,
                 settings_next='/settings/general')
    assert saved.location == '/settings/general'
    page = client.get('/settings/features').data
    assert f'value="{ORIGIN}"'.encode() in page
    assert b'name="enabled" value="1"\n        checked' in page
    assert b'Enter a new token to replace the saved token' in page
    assert TOKEN.encode() not in page
    original_stamp = post(SETTINGS + '/test', origin=ORIGIN).json['verified']
    assert original_stamp
    configure(post, token='')
    assert original_stamp.encode() in client.get('/settings/features').data
    assert post(SETTINGS, operation='save', enabled='1', origin=ORIGIN,
                web_origin='https://analysts.example.test:9443', api_token='dz_replacement_fixture').status_code == 303
    assert b'<span id="dz-verified">Never</span>' in client.get('/settings/features').data
    assert post(SETTINGS + '/test', origin=ORIGIN).json['verified']
    assert server.calls[-1][2] == 'Bearer dz_replacement_fixture'

    subprocess.run([sys.executable, '-c', """
from app import app, db
from dropzone import FEATURE, settings
from user_features import credential
with app.app_context():
    user = db().execute("SELECT * FROM users WHERE username='ioc-user'").fetchone()
    saved = settings(db(), user)
    assert saved['enabled'] and saved['configured'] and saved['verified']
    assert saved['origin'] == 'https://dropzone.example.test'
    assert saved['web_origin'] == 'https://analysts.example.test:9443'
    assert credential(db(), user, FEATURE) == 'dz_replacement_fixture'
"""], env={**os.environ, 'MWS_CREDENTIAL_ENCRYPTION_KEY': 'aa' * 32}, check=True)


def test_test_current_url_missing_credentials_and_csrf(workflow, monkeypatch):
    server, client, _, post, _ = workflow
    other = 'https://second-dropzone.example.test'
    monkeypatch.setenv('MWS_DROPZONE_DESTINATIONS', f'{ORIGIN}=TLP:AMBER,{other}=TLP:AMBER')
    assert 'server URL' in post(SETTINGS + '/test', origin='').json['message']
    assert 'API token' in post(SETTINGS + '/test', origin=ORIGIN).json['message']
    assert not server.calls
    assert configure(post).status_code == 303
    stamp = post(SETTINGS + '/test', origin=ORIGIN).json['verified']
    assert stamp
    assert post(SETTINGS + '/test', origin='').status_code == 400
    assert post(SETTINGS + '/test', origin=other).status_code == 400
    result = post(SETTINGS + '/test', origin=other, api_token='dz_unsaved_destination')
    assert result.status_code == 200 and result.json['verified'] is None
    assert 'entered settings' in result.json['message']
    page = client.get('/settings/features').data
    assert f'value="{ORIGIN}"'.encode() in page and other.encode() not in page
    assert stamp.encode() in page
    assert all(call[0] == 'GET' for call in server.calls)
    assert client.post(SETTINGS, data={'operation': 'remove'}).status_code == 403
    assert client.post(SETTINGS + '/test', data={'origin': ORIGIN}).status_code == 403


@pytest.mark.parametrize('probe,message,category', [
    (URLError(ConnectionRefusedError('sensitive')), 'unreachable', 'server_unreachable'),
    (URLError(TimeoutError('sensitive')), 'timed out', 'connection_timeout'),
    (URLError(ssl.SSLCertVerificationError('sensitive')), 'certificate verification failed', 'certificate_verification'),
    ((200, {'status': 'ok', 'private': 'sensitive'}), 'unexpected API response', 'unexpected_response'),
    ((405, {'detail': 'sensitive'}), 'capability is unavailable', 'unsupported_api'),
])
def test_connection_transport_feedback(workflow, probe, message, category, caplog):
    server, _, _, post, _ = workflow
    server.probe = probe
    with caplog.at_level('INFO'):
        result = post(SETTINGS + '/test', origin=ORIGIN, api_token=TOKEN)
    assert result.status_code == 400
    assert message in result.json['message']
    assert category in caplog.text
    assert b'sensitive' not in result.data and 'sensitive' not in caplog.text and TOKEN not in caplog.text


def test_connection_button_feedback_and_preserves_draft():
    subprocess.run(['node', '-e', """
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const vm = require('node:vm');

const fields = {origin: 'https://unsaved.example.test', api_token: 'fixture', enabled: '1'};
const form = {dataset: {test: '/mws/account/features/dropzone/test'}};
const status = {setAttribute() {}, removeAttribute() {}};
const verified = {textContent: 'Previously verified'};
const button = {disabled: true, textContent: 'Test Connection',
                addEventListener(name, handler) { assert.equal(name, 'click'); this.click = handler; }};
let requests = 0;
let respond;
const context = {
  document: {getElementById: id => ({
    'dz-settings': form, 'dz-test': button, 'dz-test-status': status, 'dz-verified': verified,
  })[id]},
  FormData: class {
    constructor(target) { assert.equal(target, form); this.fields = {...fields}; }
  },
  fetch: (url, options) => {
    requests++;
    assert.equal(url, form.dataset.test);
    assert.equal(options.method, 'POST');
    assert.deepEqual(options.body.fields, fields);
    return new Promise(resolve => { respond = resolve; });
  },
};
vm.runInNewContext(readFileSync('static/vt-connection.js', 'utf8'), context);
(async () => {
  assert.equal(button.disabled, false);
  const test = button.click();
  assert.equal(button.disabled, true);
  assert.equal(status.textContent, 'Testing connection…');
  await button.click();
  assert.equal(requests, 1);
  respond({ok: true, headers: {get: () => 'application/json'},
           json: async () => ({message: 'Tested entered settings', verified: null})});
  await test;
  assert.equal(status.textContent, 'Tested entered settings');
  assert.equal(verified.textContent, 'Previously verified');
  assert.equal(button.disabled, false);

  const retry = button.click();
  respond({ok: false, status: 500, headers: {get: () => 'text/html'}});
  await retry;
  assert.match(status.textContent, /HTTP 500/);
  assert.equal(button.disabled, false);
  assert.deepEqual(fields, {origin: 'https://unsaved.example.test', api_token: 'fixture', enabled: '1'});
})().catch(error => { console.error(error); process.exitCode = 1; });
"""], cwd=Path(__file__).resolve().parents[1], check=True)


@pytest.mark.parametrize('value,canonical', [
    ('https://dropzone.example.test/', 'https://dropzone.example.test'),
    ('https://localhost:8443', 'https://localhost:8443'),
    ('http://localhost:8000/', 'http://localhost:8000'),
    ('http://127.0.0.1:8000', 'http://127.0.0.1:8000'),
    ('http://[::1]:8000', 'http://[::1]:8000'),
    ('http://dev.example.test:443', 'http://dev.example.test:443'),
])
def test_development_origin_validation(value, canonical):
    assert dropzone_client.destination(value, allow_http=True) == canonical
    if value.startswith('http:'):
        with pytest.raises(ValueError, match='MWS_DROPZONE_ALLOW_HTTP'):
            dropzone_client.destination(value)
    else:
        assert dropzone_client.destination(value) == canonical


@pytest.mark.parametrize('value', [
    'ftp://localhost:8000', 'http://user:password@localhost:8000',
    'http://bad_host:8000', 'http://localhost:99999', 'http://localhost:0',
    'http://localhost:8000/path', 'http://localhost:8000/?a=1', 'http://localhost:8000/#fragment',
    'http://[bad::host]:8000', 'http://example.test\\@localhost',
])
def test_development_origin_validation_still_rejects_malformed_origins(value):
    with pytest.raises(ValueError):
        dropzone_client.destination(value, allow_http=True)


@pytest.mark.parametrize('prefix', ['', '/mws'])
def test_http_development_connection(workflow, monkeypatch, prefix):
    server, _, cid, _, _ = workflow
    origin = 'http://localhost:8000'
    monkeypatch.setenv('MWS_DROPZONE_DESTINATIONS', f'{origin}=TLP:AMBER,{ORIGIN}=TLP:AMBER')
    middleware = app.wsgi_app
    while not isinstance(middleware, MountMiddleware):
        middleware = middleware.app
    monkeypatch.setattr(middleware, 'prefix', prefix)
    monkeypatch.setitem(app.config, 'SESSION_COOKIE_PATH', prefix or '/')
    monkeypatch.setitem(app.config, 'MWS_DROPZONE_ALLOW_HTTP', False)
    client = app.test_client()
    base = 'http://localhost' + prefix + '/'
    with client.session_transaction(base_url=base) as session:
        session.update(uid=1, version=1, csrf='development')

    def post(path, **fields):
        return client.post(path, base_url=base, data={'csrf': 'development', **fields})

    options = {'origin': origin, 'api_token': TOKEN}
    assert b'Enter the HTTPS origin' in client.get('/settings/features', base_url=base).data
    assert b'MWS_DROPZONE_ALLOW_HTTP' in post(SETTINGS, operation='save', enabled='1', **options).data
    assert 'disabled' in post(SETTINGS + '/test', **options).json['message']
    assert not server.calls
    monkeypatch.setitem(app.config, 'MWS_DROPZONE_ALLOW_HTTP', True)
    unapproved = {'origin': 'http://localhost:8888', 'api_token': TOKEN}
    assert post(SETTINGS, operation='save', enabled='1', **unapproved).status_code == 400
    assert post(SETTINGS + '/test', **unapproved).status_code == 400
    assert not server.calls
    assert post(SETTINGS, operation='save', enabled='1', **options).location == prefix + '/settings/features'
    assert post(SETTINGS, operation='save', enabled='1', origin=origin, api_token='').status_code == 303

    requested = []
    transport = server.open

    def capture(request, **kwargs):
        requested.append(request.full_url)
        return transport(request, **kwargs)

    monkeypatch.setattr(server, 'open', capture)
    assert post(SETTINGS + '/test', origin=origin).json['verified']
    assert len(requested) == 1 and requested[0].startswith(origin + dropzone_client.ACQUISITIONS)
    assert UUID(requested[0].rsplit('/', 1)[1]).version == 4
    assert server.calls[-1][2] == 'Bearer ' + TOKEN
    page = client.get('/settings/features', base_url=base).data
    assert b'Enter the HTTP or HTTPS origin' in page
    assert b'id="dz-http-warning" class="muted" >' in page
    assert f'value="{origin}"'.encode() in page and b'Token configured' in page
    assert TOKEN.encode() not in page
    status = client.get(f'/cases/{cid}/indicators/dropzone', base_url=base).json
    assert status['reason'] is None and status['origin'] == origin
    assert post(SETTINGS + '/test', origin=ORIGIN, api_token=TOKEN).status_code == 200
    assert requested[-1].startswith(ORIGIN + '/api/')
    server.submit = 'completed'
    status_path = f'/cases/{cid}/indicators/dropzone'
    row = status['rows'][0]
    assert post(status_path, confirmed='1', tlp='TLP:AMBER', origin=origin,
                indicator_id=row['indicator_id'], digest=row['digest']).json['state'] == 'confirmed'
    assert client.get(status_path, base_url=base).json['rows'][0]['url'] == origin + '/admin/files/' + FILE
    monkeypatch.setitem(app.config, 'MWS_DROPZONE_ALLOW_HTTP', False)
    disabled = client.get(status_path, base_url=base).json
    assert 'MWS_DROPZONE_ALLOW_HTTP' in disabled['reason'] and disabled['rows'][0]['url'] is None
    assert post(SETTINGS + '/test', origin=origin).status_code == 400
    assert post(SETTINGS, operation='save', enabled='0', origin=origin, api_token='').status_code == 303


@pytest.mark.parametrize(('dotenv_value', 'environment_value', 'expected'), [
    (' TrUe ', None, 'True'), ('false', None, 'False'), ('on', '0', 'False'),
    ('0', 'yes', 'True'), ('typo', None, 'False'),
])
def test_flask_dotenv_boolean_and_environment_precedence(tmp_path, dotenv_value, environment_value, expected):
    checkout = Path(__file__).resolve().parents[1]
    (tmp_path / '.env').write_text(f"MWS_DROPZONE_ALLOW_HTTP='{dotenv_value}'\n")
    environment = {**os.environ, 'PYTHONPATH': str(checkout), 'MARE_DATA_DIR': str(tmp_path / 'data')}
    environment.pop('MWS_DROPZONE_ALLOW_HTTP', None)
    environment.pop('FLASK_SKIP_DOTENV', None)
    if environment_value is not None:
        environment['MWS_DROPZONE_ALLOW_HTTP'] = environment_value
    result = subprocess.run([sys.executable, '-m', 'flask', '--app', 'app', 'shell'],
                            input="print('DROPZONE_HTTP=' + repr(app.config['MWS_DROPZONE_ALLOW_HTTP']))\n",
                            cwd=tmp_path, env=environment, capture_output=True, text=True, check=True)
    assert 'DROPZONE_HTTP=' + expected in result.stdout


def test_verified_tls_and_redirect_policy(monkeypatch):
    from urllib.request import Request, HTTPSHandler
    from vt_assessment import NoRedirect

    for variable in ('REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE', 'SSL_CERT_FILE'):
        monkeypatch.delenv(variable, raising=False)
    transport = dropzone_client.DropZoneClient(ORIGIN, TOKEN, 4, 6, allow_http=True)
    https = next(handler for handler in transport.opener.handlers if isinstance(handler, HTTPSHandler))
    assert https._context.verify_mode == ssl.CERT_REQUIRED
    assert https._context.check_hostname
    redirects = next(handler for handler in transport.opener.handlers if isinstance(handler, NoRedirect))
    request = Request('http://localhost:8000', headers={'Authorization': 'Bearer ' + TOKEN})
    assert redirects.redirect_request(request, None, 302, 'Found', {}, 'http://unapproved.test') is None


@pytest.mark.parametrize('prefix', ['', '/mws'])
def test_explicit_env_file_drives_authenticated_dropzone_workflow(tmp_path, prefix):
    checkout = Path(__file__).resolve().parents[1]
    env_file = tmp_path / 'mws.env'
    env_file.write_text(
        'MWS_DROPZONE_ALLOW_HTTP=true\n'
        'MWS_DROPZONE_DESTINATIONS=http://127.0.0.1:8000=TLP:AMBER\n'
        f'MWS_BASE_PATH={prefix}\n'
        f'MWS_CREDENTIAL_ENCRYPTION_KEY={"aa" * 32}\n'
    )
    environment = {**os.environ, 'PYTHONPATH': str(checkout), 'MARE_DATA_DIR': str(tmp_path / 'data')}
    for key in ('MWS_DROPZONE_ALLOW_HTTP', 'MWS_DROPZONE_DESTINATIONS', 'MWS_BASE_PATH',
                'MWS_CREDENTIAL_ENCRYPTION_KEY', 'MARE_SECURE_COOKIES', 'FLASK_SKIP_DOTENV'):
        environment.pop(key, None)
    script = """
from email.message import Message
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError
from werkzeug.security import generate_password_hash
from app import app, db, run
from dropzone_client import ACQUISITIONS
from uuid import UUID
from user_features import credential

origin = 'http://127.0.0.1:8000'
api_token = 'dz_env_file_test_fixture'
base = 'http://localhost' + app.config['APPLICATION_ROOT'].rstrip('/') + '/'
assert app.config['MWS_DROPZONE_ALLOW_HTTP'] is True
with app.app_context():
    run('INSERT INTO users(username,password,role,forced) VALUES(?,?,?,0)',
        ('env-analyst', generate_password_hash('test-password-long-enough'), 'User'))

client = app.test_client()
assert client.get('/login', base_url=base).status_code == 200
with client.session_transaction(base_url=base) as session:
    csrf = session['csrf']
logged_in = client.post('/login', base_url=base,
                        data={'csrf': csrf, 'username': 'env-analyst', 'password': 'test-password-long-enough'})
assert logged_in.status_code == 302
with client.session_transaction(base_url=base) as session:
    csrf = session['csrf']
page = client.get('/settings/features', base_url=base)
assert b'HTTP is enabled for development use.' in page.data
saved = client.post('/account/features/dropzone', base_url=base, data={
    'csrf': csrf, 'operation': 'save', 'enabled': '1', 'origin': origin, 'api_token': api_token,
})
assert saved.status_code == 303
page = client.get('/settings/features', base_url=base)
assert origin.encode() in page.data and b'Token configured' in page.data
assert api_token.encode() not in page.data
with app.app_context():
    user = db().execute('SELECT * FROM users WHERE username=?', ('env-analyst',)).fetchone()
    assert credential(db(), user, 'dropzone') == api_token
    encrypted = db().execute('SELECT ciphertext FROM user_feature_credentials WHERE user_id=?', (user['id'],)).fetchone()[0]
    assert api_token.encode() not in encrypted

def mock_probe(request, **kwargs):
    assert request.full_url.startswith(origin + ACQUISITIONS)
    assert UUID(request.full_url.rsplit('/', 1)[1]).version == 4
    assert request.get_method() == 'GET' and request.data is None
    assert request.get_header('Authorization') == 'Bearer ' + api_token
    headers = Message()
    headers['Content-Type'] = 'application/json'
    raise HTTPError(request.full_url, 404, 'fixture', headers, BytesIO(b'{"detail":{"code":"job_not_found","message":"Acquisition job not found."}}'))

with patch('dropzone_client.build_opener') as opener:
    opener.return_value.open.side_effect = mock_probe
    tested = client.post('/account/features/dropzone/test', base_url=base,
                         data={'csrf': csrf, 'origin': origin, 'api_token': ''})
    opener.return_value.open.assert_called_once()
assert tested.status_code == 200 and tested.json['verified']
print('VERIFIED_ENV_FILE_WORKFLOW')
"""
    result = subprocess.run(
        [sys.executable, '-m', 'flask', '--env-file', str(env_file), '--app', 'app', 'shell'],
        cwd=tmp_path, env=environment, input=f'exec({script!r})\n', text=True, capture_output=True, check=True,
    )
    assert 'VERIFIED_ENV_FILE_WORKFLOW' in result.stdout, result.stderr
    assert 'DropZone HTTP development support is enabled' in result.stderr


@pytest.mark.parametrize('prefix', ['', '/mws'])
@pytest.mark.parametrize('tlp', TLP_DESIGNATIONS)
def test_approved_internal_destination_preserves_case_tlp(workflow, monkeypatch, prefix, tlp):
    server, _, cid, _, path = workflow
    mounted = app.wsgi_app
    while not isinstance(mounted, MountMiddleware):
        mounted = mounted.app
    monkeypatch.setattr(mounted, 'prefix', prefix)
    monkeypatch.setitem(app.config, 'SESSION_COOKIE_PATH', prefix or '/')
    # Root exercises the existing allowlist format. Mounted deployment uses a bare origin.
    if prefix:
        monkeypatch.setenv('MWS_DROPZONE_DESTINATIONS', ORIGIN)
    client = app.test_client()
    base = f'http://localhost{prefix}/'
    with client.session_transaction(base_url=base) as session:
        session.update(uid=1, version=1, csrf='internal')
    run_in_app('UPDATE cases SET tlp=? WHERE id=?', (tlp, cid))
    saved = client.post(SETTINGS, base_url=base, data={
        'csrf': 'internal', 'operation': 'save', 'enabled': '1', 'origin': ORIGIN, 'api_token': TOKEN,
    })
    assert saved.location == prefix + '/settings/features'
    status = client.get(path, base_url=base).json
    assert status['reason'] is None and status['tlp'] == tlp and not server.calls
    row = status['rows'][0]
    server.submit = 'completed'
    result = client.post(path, base_url=base, data={
        'csrf': 'internal', 'confirmed': '1', 'tlp': tlp, 'origin': ORIGIN,
        'indicator_id': row['indicator_id'], 'digest': row['digest'],
    })
    assert result.json['state'] == 'confirmed'
    status = client.get(path, base_url=base).json
    assert status['tlp'] == tlp
    assert status['rows'][0]['url'] == ORIGIN + '/admin/files/' + FILE
    public = app.test_client().get('/dashboards/cases/data', base_url=base).json['active']
    assert bool(public) == (tlp == 'TLP:CLEAR')


def test_internal_destination_readiness_reports_actual_configuration_problem(workflow, monkeypatch):
    server, client, _, post, path = workflow
    assert 'Enable DropZone' in client.get(path).json['reason']
    configure(post, token='')
    assert 'destination and token' in client.get(path).json['reason']
    configure(post)
    run_in_app('UPDATE dropzone_settings SET origin=?', ('ftp://invalid.example.test',))
    assert 'valid DropZone server origin' in client.get(path).json['reason']
    run_in_app('UPDATE dropzone_settings SET origin=?', (ORIGIN,))
    monkeypatch.setenv('MWS_DROPZONE_DESTINATIONS', 'https://other.example.test')
    assert 'not approved as an internal service' in client.get(path).json['reason']
    assert submit(client, post, path).status_code == 403
    assert not server.calls


@pytest.mark.parametrize('value,expected', [
    (None, True), ('true', True), ('1', True), ('on', True), ('yes', True),
    (' FALSE ', False), ('0', False), ('off', False), ('no', False),
    ('', True), ('typo', True),
])
def test_tls_config_from_environment_file(tmp_path, value, expected):
    checkout = Path(__file__).resolve().parents[1]
    env_file = tmp_path / 'mws.env'
    env_file.write_text('' if value is None else f"MWS_DROPZONE_VERIFY_TLS='{value}'\n")
    environment = {**os.environ, 'PYTHONPATH': str(checkout), 'MARE_DATA_DIR': str(tmp_path / 'data')}
    environment.pop('MWS_DROPZONE_VERIFY_TLS', None)
    environment.pop('FLASK_SKIP_DOTENV', None)
    result = subprocess.run(
        [sys.executable, '-m', 'flask', '--env-file', str(env_file), '--app', 'app', 'shell'],
        cwd=tmp_path, env=environment, text=True, capture_output=True, check=True,
        input="print('TLS_CONFIG=' + repr(app.config['MWS_DROPZONE_VERIFY_TLS']))\n",
    )
    assert f'TLS_CONFIG={expected}' in result.stdout
    diagnostic = 'enabled' if expected else 'disabled by administrator configuration'
    assert f'DropZone TLS certificate verification: {diagnostic}' in result.stderr


@pytest.mark.parametrize('prefix', ['', '/mws'])
def test_dropzone_tls_override_applies_to_probe_submit_and_poll(workflow, monkeypatch, prefix):
    import vt_assessment

    server, _, cid, _, path = workflow
    mounted = app.wsgi_app
    while not isinstance(mounted, MountMiddleware):
        mounted = mounted.app
    monkeypatch.setattr(mounted, 'prefix', prefix)
    monkeypatch.setitem(app.config, 'SESSION_COOKIE_PATH', prefix or '/')
    monkeypatch.setitem(app.config, 'MWS_DROPZONE_VERIFY_TLS', False)
    monkeypatch.setitem(app.config, 'MWS_DROPZONE_ALLOW_HTTP', False)
    contexts = []

    def opener(*, context=None):
        contexts.append(context)
        return server

    monkeypatch.setattr(dropzone_client, 'build_opener', opener)
    client = app.test_client()
    base = f'http://localhost{prefix}/'
    with client.session_transaction(base_url=base) as session:
        session.update(uid=1, version=1, csrf='tls')

    def post(route, **fields):
        return client.post(route, base_url=base, data={'csrf': 'tls', **fields})

    warning = b'TLS certificate verification is disabled for DropZone connections by the application administrator.'
    assert warning in client.get('/settings/features', base_url=base).data
    assert post(SETTINGS + '/test', origin='https://unapproved.example.test', api_token=TOKEN).status_code == 400
    assert post(SETTINGS + '/test', origin=ORIGIN.replace('https:', 'http:'), api_token=TOKEN).status_code == 400
    assert not contexts and not server.calls
    assert post(SETTINGS, operation='save', enabled='1', origin=ORIGIN, api_token=TOKEN).status_code == 303
    assert post(SETTINGS + '/test', origin=ORIGIN).json['verified']
    row = client.get(path, base_url=base).json['rows'][0]
    assert post(path, origin=ORIGIN, tlp='TLP:AMBER', confirmed='1',
                indicator_id=row['indicator_id'], digest=row['digest']).json['state'] == 'pending'
    request_id = client.get(path, base_url=base).json['pending'][0]
    assert post(path + '/status', request_id=request_id).json['state'] == 'confirmed'
    assert len(contexts) == 3
    assert all(context.verify_mode == ssl.CERT_NONE and not context.check_hostname for context in contexts)
    assert vt_assessment.trusted_tls_context().verify_mode == ssl.CERT_REQUIRED

    monkeypatch.setitem(app.config, 'MWS_DROPZONE_VERIFY_TLS', True)
    assert warning not in client.get('/settings/features', base_url=base).data
    assert post(SETTINGS + '/test', origin=ORIGIN).json['verified']
    assert contexts[-1] is None


def test_dropzone_tls_override_preserves_custom_ca_and_redirect_policy(monkeypatch, tmp_path):
    from urllib.request import Request, HTTPSHandler
    import certifi
    import vt_assessment

    monkeypatch.setattr(dropzone_client, 'build_opener', vt_assessment.build_opener)
    monkeypatch.setenv('REQUESTS_CA_BUNDLE', certifi.where())

    def tls_context(opener):
        return next(handler._context for handler in opener.handlers if isinstance(handler, HTTPSHandler))

    verified = tls_context(dropzone_client.DropZoneClient(ORIGIN, TOKEN, 4, 6).opener)
    assert verified.verify_mode == ssl.CERT_REQUIRED and verified.check_hostname and verified.get_ca_certs()

    monkeypatch.setenv('REQUESTS_CA_BUNDLE', str(tmp_path / 'missing.pem'))
    with pytest.raises(dropzone_client.DropZoneError, match='trust could not be configured'):
        dropzone_client.DropZoneClient(ORIGIN, TOKEN, 4, 6)
    transport = dropzone_client.DropZoneClient(ORIGIN, TOKEN, 4, 6, verify_tls=False)
    context = tls_context(transport.opener)
    assert context.verify_mode == ssl.CERT_NONE and not context.check_hostname
    redirect = next(handler for handler in transport.opener.handlers if isinstance(handler, vt_assessment.NoRedirect))
    request = Request(ORIGIN, headers={'Authorization': 'Bearer ' + TOKEN})
    assert redirect.redirect_request(request, None, 302, 'Found', {}, 'https://unapproved.example.test') is None

    with pytest.raises(vt_assessment.TrustConfigurationError):
        vt_assessment.build_opener()
    monkeypatch.setenv('REQUESTS_CA_BUNDLE', certifi.where())
    vt_context = tls_context(vt_assessment.build_opener())
    assert vt_context.verify_mode == ssl.CERT_REQUIRED and vt_context.check_hostname


def test_connection_probe_uses_fresh_uuid_instead_of_nil(workflow, monkeypatch):
    server, _, _, post, _ = workflow
    nil = '00000000-0000-0000-0000-000000000000'
    original = server.open
    requested = []
    headers = Message()
    headers['Content-Type'] = 'text/plain'

    def old_probe_rejected(request, **kwargs):
        requested.append(request)
        if request.full_url.endswith('/' + nil):
            raise HTTPError(request.full_url, 400, 'Bad Request', headers, io.BytesIO(b'Bad Request'))
        return original(request, **kwargs)

    monkeypatch.setattr(server, 'open', old_probe_rejected)
    transport = dropzone_client.DropZoneClient(ORIGIN, TOKEN, 4, 6)
    with pytest.raises(dropzone_client.DropZoneError, match='HTTP 400') as error:
        transport.request(dropzone_client.ACQUISITIONS + nil, 404, probe=True)
    assert error.value.status == 400
    for _ in range(2):
        assert post(SETTINGS + '/test', origin=ORIGIN, api_token=TOKEN).status_code == 200
    urls = [request.full_url for request in requested[1:]]
    assert len(set(urls)) == 2
    assert all(url.startswith(ORIGIN + dropzone_client.ACQUISITIONS) and
               UUID(url.rsplit('/', 1)[1]).version == 4 for url in urls)
    assert all(request.get_method() == 'GET' and request.data is None for request in requested)


@pytest.mark.parametrize('status,media,body,category', [
    (400, 'text/plain', b'Invalid host header', 'probe_invalid_host'),
    (400, 'application/json', b'{"detail":"secret"}', 'invalid_probe_request'),
    (422, 'application/json', b'{"detail":"Invalid job ID"}', 'invalid_probe_request'),
    (302, 'text/html', b'<html>secret</html>', 'probe_redirect'),
    (404, 'application/json', b'not JSON secret', 'probe_invalid_json'),
    (404, 'application/json', b'{"detail":{"code":"job_not_found"}}', 'unexpected_response'),
    (404, 'application/json', b'{"detail":"Not Found"}', 'unsupported_api'),
])
def test_probe_errors_log_safe_endpoint_and_status(workflow, status, media, body, category, caplog):
    server, _, _, post, _ = workflow
    headers = Message()
    headers['Content-Type'] = media
    headers['Location'] = 'https://elsewhere.example.test/secret'
    server.probe = HTTPError('', status, 'mock', headers, io.BytesIO(body))
    with caplog.at_level('INFO'):
        response = post(SETTINGS + '/test', origin=ORIGIN, api_token=TOKEN)
    assert response.status_code == 400
    assert f'endpoint={dropzone_client.PROBE_ENDPOINT}' in caplog.text
    assert f'upstream_status={status}' in caplog.text and category in caplog.text
    assert b'secret' not in response.data and 'secret' not in caplog.text and TOKEN not in caplog.text
    assert len(server.calls) == 1


@pytest.mark.parametrize('prefix,web_origin', [
    ('', 'https://198.51.100.20:9443'), ('/mws', 'https://dropzone.analysts.example.test'),
])
def test_independent_web_origin_and_existing_association(workflow, monkeypatch, prefix, web_origin):
    server, _, cid, _, path = workflow
    origin = 'https://192.0.2.10:8443'
    monkeypatch.setenv('MWS_DROPZONE_DESTINATIONS', origin)
    mounted = app.wsgi_app
    while not isinstance(mounted, MountMiddleware):
        mounted = mounted.app
    monkeypatch.setattr(mounted, 'prefix', prefix)
    monkeypatch.setitem(app.config, 'SESSION_COOKIE_PATH', prefix or '/')
    client = app.test_client()
    base = f'http://localhost{prefix}/'
    with client.session_transaction(base_url=base) as session:
        session.update(uid=1, version=1, csrf='web-origin')

    def post(route, **fields):
        return client.post(route, base_url=base, data={'csrf': 'web-origin', **fields})

    def save(web='', token=''):
        return post(SETTINGS, operation='save', enabled='1', origin=origin, web_origin=web, api_token=token)

    requested = []
    opener = server.open

    def capture(request, **kwargs):
        requested.append(request.full_url)
        return opener(request, **kwargs)

    monkeypatch.setattr(server, 'open', capture)
    assert save(token=TOKEN).location == prefix + '/settings/features'
    verified = post(SETTINGS + '/test', origin=origin, web_origin=web_origin).json['verified']
    assert verified
    row = client.get(path, base_url=base).json['rows'][0]
    server.submit = 'completed'
    assert post(path, confirmed='1', origin=origin, tlp='TLP:AMBER',
                indicator_id=row['indicator_id'], digest=row['digest']).json['state'] == 'confirmed'
    details = '/admin/files/' + FILE
    assert client.get(path, base_url=base).json['rows'][0]['url'] == origin + details

    for invalid in ('https://user:password@example.test', 'https://example.test/d/capability',
                    'https://example.test/?sig=secret', 'ftp://example.test', 'https://example.test/#token'):
        assert save(web=invalid).status_code == 400
    assert save(web=web_origin).status_code == 303
    assert client.get(path, base_url=base).json['rows'][0]['url'] == web_origin + details
    page = client.get('/settings/features', base_url=base).data
    assert web_origin.encode() in page and verified.encode() in page and TOKEN.encode() not in page
    assert len(requested) == 2 and all(url.startswith(origin + '/api/v1/') for url in requested)
    assert post(SETTINGS + '/test', origin=web_origin, api_token=TOKEN).status_code == 400
    assert len(requested) == 2

    with app.app_context():
        record = db().execute('SELECT origin,file_id,file_url FROM dropzone_requests').fetchone()
        assert tuple(record) == (origin, FILE, origin + details)
        uid = run("INSERT INTO users(username,password,role,forced) VALUES('second-viewer','x','User',0)").lastrowid
    other = app.test_client()
    with other.session_transaction(base_url=base) as session:
        session.update(uid=uid, version=1, csrf='other')
    assert other.get(path, base_url=base).json['rows'][0]['url'] == origin + details
    other_web = 'https://different-viewer.example.test'
    assert other.post(SETTINGS, base_url=base, data={
        'csrf': 'other', 'operation': 'save', 'enabled': '1', 'origin': origin,
        'web_origin': other_web, 'api_token': 'dz_other_viewer_fixture',
    }).status_code == 303
    assert other.get(path, base_url=base).json['rows'][0]['url'] == other_web + details
    assert client.get(path, base_url=base).json['rows'][0]['url'] == web_origin + details
    different_instance = 'https://192.0.2.11:8443'
    monkeypatch.setenv('MWS_DROPZONE_DESTINATIONS', f'{origin},{different_instance}')
    assert other.post(SETTINGS, base_url=base, data={
        'csrf': 'other', 'operation': 'save', 'enabled': '1', 'origin': different_instance,
        'web_origin': other_web, 'api_token': 'dz_second_installation_fixture',
    }).status_code == 303
    assert other.get(path, base_url=base).json['rows'][0]['url'] == origin + details
    run_in_app('UPDATE dropzone_requests SET file_url=?', (origin + '/d/private-capability',))
    assert client.get(path, base_url=base).json['rows'][0]['url'] is None


def test_retry_after_authoritative_failure_preserves_history_and_backup(workflow):
    server, client, cid, post, path = workflow
    configure(post)
    assert submit(client, post, path).json['state'] == 'pending'
    assert submit(client, post, path).status_code == 409
    request_id = client.get(path).json['pending'][0]
    server.poll = 'failed'
    assert post(path + '/status', request_id=request_id).json['state'] == 'failed'
    status = client.get(path).json
    row = status['rows'][0]
    assert (row['state'], row['error'], row['recovery'], row['blocked'], row['url']) == (
        'failed', 'quota_exhausted', 'retry', False, None,
    )
    assert not status['pending'] and len(server.calls) == 2
    server.submit = 'completed'
    assert submit(client, post, path).json['state'] == 'confirmed'
    assert submit(client, post, path).status_code == 409
    status = client.get(path).json
    assert status['rows'][0]['state'] == 'confirmed' and status['rows'][0]['url'].endswith(FILE)
    assert [record['state'] for record in status['history']] == ['confirmed', 'failed']
    with app.app_context():
        assert db().execute("SELECT 1 FROM audit WHERE action LIKE 'DropZone request % failed in case %'").fetchone()
    archive = post(f'/cases/{cid}/backup')
    with zipfile.ZipFile(io.BytesIO(archive.data)) as zipped:
        metadata = json.loads(zipped.read(next(name for name in zipped.namelist() if name.endswith('/case-data.json'))))
    assert metadata['dropzone_request_history'][0]['error'] == 'quota_exhausted'
    assert TOKEN not in json.dumps(metadata) and 'private provider body' not in json.dumps(metadata)
    other_destination()
    review = post('/import-export/import-raw', backup=(io.BytesIO(archive.data), 'backup.zip'))
    assert apply_preview(client, review, 'ioc-token').status_code == 302
    with app.app_context():
        imported = db().execute('SELECT MAX(id) FROM cases').fetchone()[0]
    restored = client.get(f'/cases/{imported}/indicators/dropzone').json
    assert restored['rows'][0]['state'] == 'confirmed'
    assert {item['state'] for item in restored['history']} == {'confirmed', 'failed'}


def test_uncertain_known_job_can_reconcile_without_resubmission(workflow):
    server, client, _, post, path = workflow
    configure(post)
    server.submit = (202, {
        'id': JOB, 'status_url': ORIGIN + dropzone_client.ACQUISITIONS + JOB,
        'provider': 'virustotal', 'hash_type': 'md5', 'requested_hash': DIGESTS[0],
        'status': 'completed', 'file': {'id': FILE, 'md5': 'f' * 32},
    })
    assert submit(client, post, path).json['state'] == 'uncertain'
    status = client.get(path).json
    assert status['rows'][0]['blocked'] and status['rows'][0]['url'] is None and status['pending']
    assert submit(client, post, path).status_code == 409
    assert post(path + '/status', request_id=status['pending'][0]).json['state'] == 'confirmed'
    assert [call[0] for call in server.calls] == ['POST', 'GET']


def test_authorization_failure_requires_recovery_before_retry(workflow):
    server, client, _, post, path = workflow
    configure(post)
    server.submit = (403, {'detail': {'code': 'permission_denied', 'message': 'private body'}})
    assert submit(client, post, path).json['state'] == 'rejected'
    assert client.get(path).json['rows'][0]['recovery'] == 'blocked'
    blocked = submit(client, post, path)
    assert blocked.status_code == 409 and 'permission denied' in blocked.json['error']
    assert len(server.calls) == 1
    configure(post, token='dz_replacement_fixture')
    assert client.get(path).json['rows'][0]['recovery'] == 'retry'
    assert submit(client, post, path).json['state'] == 'rejected'


def test_web_origin_migration_keeps_existing_config_and_is_repeatable():
    import sqlite3
    from dropzone import initialize

    with sqlite3.connect(':memory:') as connection:
        connection.execute('''
            CREATE TABLE dropzone_settings (
                user_id INTEGER PRIMARY KEY, origin TEXT NOT NULL, credential_version TEXT, verified TEXT
            )
        ''')
        connection.execute('INSERT INTO dropzone_settings VALUES(?,?,?,?)', (1, ORIGIN, 'saved-version', STAMP))
        initialize(connection)
        initialize(connection)
        assert connection.execute('SELECT * FROM dropzone_settings').fetchone() == (
            1, ORIGIN, 'saved-version', STAMP, '',
        )
