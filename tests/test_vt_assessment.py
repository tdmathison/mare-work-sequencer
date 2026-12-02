import io
import json
import time
import zipfile
from urllib.error import HTTPError

import pytest

from case_tlp import METADATA

from app import app, build_archive, db, package
from test_indicators import setup
import vt_assessment

SHA256 = 'a' * 64
MD5 = 'b' * 32
SHA1 = 'c' * 40


class VirusTotal:
    def __init__(self):
        self.requests = []
        self.errors = {}

    def open(self, request, *, timeout):
        resource = request.full_url.split('/api/v3/', 1)[1]
        self.requests.append((request.get_method(), resource))
        if resource in self.errors:
            code, headers = self.errors[resource]
            raise HTTPError(request.full_url, code, 'mock error', headers, io.BytesIO())
        attributes = {}
        identifier = resource.split('/')[1]
        if resource.startswith('files/'):
            identifier = SHA256
            attributes = {
                'sha256': SHA256, 'sha1': SHA1, 'md5': MD5,
                'meaningful_name': '<img src=x onerror=alert(1)>',
                'last_analysis_stats': {'malicious': 1, 'undetected': 2},
            }
        elif resource.startswith('urls/'):
            identifier = 'f' * 64
        return io.BytesIO(json.dumps({'data': {'id': identifier, 'attributes': attributes}}).encode())


def test_normalization_and_report_lookup():
    server = VirusTotal()
    examples = [
        (['MD5', MD5.upper(), ''], ('files', MD5)),
        (['SHA1', SHA1, ''], ('files', SHA1)),
        (['SHA256', SHA256, ''], ('files', SHA256)),
    ]
    for row, expected in examples:
        assert vt_assessment.observable(row) == expected
        result, retry = vt_assessment.lookup(server, 'server-key', expected)
        assert result['state'] == 'match'
        assert retry is None
    assert {method for method, _ in server.requests} == {'GET'}
    for kind, value in [
        ('domain', 'example.com'), ('url', 'https://example.com'), ('IPv4', '192.0.2.1'),
        ('IPv6', '2001:db8::1'), ('filename', 'test.exe'), ('text', SHA256),
        ('sha512', 'a' * 128), ('ssdeep', SHA256), ('tlsh', SHA256),
    ]:
        assert vt_assessment.observable([kind, value, '']) is None
    assert vt_assessment.observable(['SHA-256', '  ' + SHA256.upper() + '  ', '']) == ('files', SHA256)
    for row in [['sha256', 'z' * 64, ''], ['md5', MD5[:-1], ''], ['sha1', '', '']]:
        with pytest.raises(ValueError):
            vt_assessment.observable(row)


@pytest.mark.parametrize(('kind', 'value', 'algorithm', 'expected'), [
    ('filename|md5', 'payload.exe|' + MD5, 'md5', MD5),
    ('FILENAME|SHA1', 'sample name.exe|' + SHA1.upper(), 'sha1', SHA1),
    ('Filename + SHA-256', 'folder name|payload.exe|  ' + SHA256.upper() + ' ', 'sha256', SHA256),
])
def test_extract_composite_file_hash(kind, value, algorithm, expected):
    assert vt_assessment.extract_file_hash(kind, value) == (algorithm, expected)
    assert vt_assessment.observable((kind, value)) == ('files', expected)


@pytest.mark.parametrize('value', [
    MD5, '|' + MD5, '  |' + MD5, 'name.exe|', 'name.exe|   ',
    'name.exe|' + ('z' * 32), 'name.exe|' + MD5[:-1], 'name.exe|' + SHA1,
])
def test_malformed_composite_file_hash(value):
    with pytest.raises(ValueError):
        vt_assessment.extract_file_hash('filename|md5', value)


def test_error_and_availability_handling():
    server = VirusTotal()
    key = ('domains', 'example.com')
    for code, expected, headers, wait in [
        (404, 'not_found', {}, None),
        (429, 'error', {'Retry-After': '120'}, 120),
        (503, 'error', {}, None),
    ]:
        server.errors['domains/example.com'] = (code, headers)
        result, cooldown = vt_assessment.lookup(server, 'server-key', key)
        assert result['state'] == expected
        assert cooldown == wait
    result, _ = vt_assessment.lookup(server, 'server-key', ('files', SHA256))
    assert result['availability'] == 'Unverified'
    assert result['detected'] == 1 and result['engines'] == 3


def wait_for_assessment(client, path, **kwargs):
    for _ in range(100):
        result = client.get(path, **kwargs).json
        if result['assessment']['status'] in ('completed', 'failed'):
            return result
        time.sleep(0.05)
    pytest.fail('VirusTotal job did not finish')


def save_feature(post, key):
    assert post('/account/features/virustotal', enabled='1').status_code == 303
    assert post('/account/features/virustotal/credential', operation='save', api_key=key).status_code == 303


def test_case_assessment_report_identity_and_backup(monkeypatch):
    server = VirusTotal()
    monkeypatch.setitem(app.config, 'MWS_CREDENTIAL_ENCRYPTION_KEY', 'ab' * 32)
    monkeypatch.setenv('MWS_VT_REQUEST_INTERVAL', '1')
    monkeypatch.setattr(vt_assessment, 'build_opener', lambda *_: server)
    client, cid, post = setup()
    save_feature(post, 'test-key-kept-on-server')
    base = f'/cases/{cid}/indicators'
    path = base + '/vt-assessment'
    sections = [
        {'id': 'default', 'title': 'Initial', 'description': '',
         'rows': [['md5', MD5, 'original'], ['filename|md5', 'one.exe|' + MD5, ''], ['text', 'note', 'context']]},
        {'id': 'network', 'title': 'Network', 'description': '',
         'rows': [['sha256', SHA256, 'alias'], ['domain', 'example[.]com', 'defanged'],
                  ['FILENAME|MD5', 'two|sample file.exe| ' + MD5.upper() + ' ', 'composite'],
                  ['filename|sha1', 'three.exe|' + SHA1, ''],
                  ['filename|sha256', 'four.exe|' + SHA256, ''],
                  ['filename|sha256', 'invalid.exe|' + MD5, 'invalid composite']]},
    ]
    saved = post(base, revision='0', sections=json.dumps(sections)).json
    assert client.get(path).json['eligible'] == 6
    initial = client.get(path).json['integrations']
    composite = saved['sections'][1]['row_meta'][2]['id']
    malformed = saved['sections'][1]['row_meta'][5]['id']
    assert initial[composite]['status'] == 'not_assessed'
    assert initial[malformed]['status'] == 'invalid'
    # An installation may already have a historical assessment that skipped this row.
    with app.app_context(), db() as connection:
        connection.execute(
            'INSERT INTO vt_assessments VALUES(?,?,?,?,?,?,?,?,?,?)',
            ('prior-job', cid, 'analyst', 'completed', '2026-01-01T00:00:00Z', time.time(), 0, 1, None, None),
        )
        stored_type, stored_value, _ = saved['sections'][1]['rows'][2]
        connection.execute('INSERT INTO vt_assessment_results VALUES(?,?,?)', (
            'prior-job', 0, json.dumps({'indicator_id': composite, 'type': stored_type, 'value': stored_value,
                                       'state': 'unsupported', 'lookup_hash': None}),
        ))
    assert client.get(path).json['assessment']['unsupported'] == 1
    csv_path = package(cid) / 'iocs/indicators.csv'
    csv_before = csv_path.read_bytes()
    with app.app_context():
        standard, name = build_archive(cid, 'standard')
        with standard, zipfile.ZipFile(standard) as zipped:
            standard_csv_before = zipped.read(name + '/iocs/indicators.csv')
    with app.app_context(), db():
        db().execute("DELETE FROM role_permissions WHERE role_name='User' AND permission='indicators:write'")
    assert post(path).status_code == 403
    with app.app_context(), db():
        db().execute("INSERT INTO role_permissions VALUES('User', 'indicators:write')")
    assert client.post(path).status_code == 403
    assert post(path).status_code == 202
    result = wait_for_assessment(client, path)
    job = result['assessment']
    assert job['status'] == 'completed', job
    assert (job['total'], job['processed'], job['matches'], job['unsupported']) == (9, 9, 6, 2)
    assert (job['unique_assessed'], job['unique_found'], job['invalid']) == (3, 3, 1)
    assert (job['downloadable'], job['unverified']) == (0, 1)
    assert len(job['samples']) == 1
    assert {item['section'] for item in job['samples'][0]['indicators']} == {'Initial', 'Network'}
    assert server.requests == [('GET', 'files/' + MD5)]
    assert len(result['integrations']) == 7
    found = result['integrations'][composite]
    assert found['status'] == 'found'
    assert found['hash_type'] == 'md5' and found['lookup_hash'] == MD5
    assert found['sha256'] == SHA256 and found['url'].endswith('/gui/file/' + SHA256)
    assert found['value'] == saved['sections'][1]['rows'][2][1]
    assert 'test-key-kept-on-server' not in json.dumps(result)
    assert client.get(base).json == saved
    assert csv_path.read_bytes() == csv_before
    with app.app_context():
        standard, name = build_archive(cid, 'standard')
        with standard, zipfile.ZipFile(standard) as zipped:
            assert zipped.read(name + '/iocs/indicators.csv') == standard_csv_before

    changed = saved['sections']
    changed[0]['rows'][0][2] = 'edited description'
    changed[1]['rows'].reverse()
    changed[1]['row_meta'].reverse()
    assert post(base, revision=str(saved['revision']), sections=json.dumps(changed)).status_code == 200
    assert client.get(path).json['integrations'] == result['integrations']

    with app.app_context():
        service = app.extensions['case_sync']
        meta = service.metadata(cid)
        records = service.validate(meta)[7]
        assert len(records) == 6
        # Restore associations into a fresh case identity without restoring jobs.
        new_id = db().execute(
            "INSERT INTO cases(number,name,created,stage) VALUES('VT-RESTORE','Restored','2026',1)"
        ).lastrowid
        vt_assessment.restore_reports(db(), new_id, records)
        restored = vt_assessment.export_reports(db(), new_id, meta['indicators']['sections'])
        assert restored == meta['vt_indicator_reports']
        db().rollback()
        meta['vt_indicator_reports'][0]['report'] += '?credential=secret'
        with pytest.raises(ValueError, match='Invalid VirusTotal report URL'):
            service.validate(meta)

    archive = post(f'/cases/{cid}/backup')
    assert archive.status_code == 200
    with zipfile.ZipFile(io.BytesIO(archive.data)) as zipped:
        metadata_path = next(name for name in zipped.namelist() if name.endswith('/case-data.json'))
        metadata = json.loads(zipped.read(metadata_path))
        assert len(metadata['vt_indicator_reports']) == 6
        assert 'test-key-kept-on-server' not in json.dumps(metadata)

    from sync_helpers import apply_preview, other_destination
    other_destination()
    review = post('/import-export/import-raw', backup=(io.BytesIO(archive.data), 'backup.zip'))
    restored = apply_preview(client, review, 'ioc-token')
    assert restored.status_code == 302
    with app.app_context():
        imported = db().execute('SELECT MAX(id) FROM cases').fetchone()[0]
    assert imported != cid
    imported_result = client.get(f'/cases/{imported}/indicators/vt-assessment').json
    assert imported_result['integrations'] == result['integrations']
    assert imported_result['assessment'] is None
    assert post('/account/features/virustotal', enabled='0').status_code == 303
    assert client.get(path).status_code == 403
    assert client.get(base + '/vt-reports').json['integrations'] == result['integrations']


def test_api_access_active_job_reuse_and_cooldown(monkeypatch):
    from threading import Event
    from test_api import make_user

    started = Event()
    resume = Event()
    server = VirusTotal()
    server.errors['files/' + SHA256] = (429, {'Retry-After': '120'})

    class DelayedResponse:
        def open(self, request, *, timeout):
            assert request.get_header("X-apikey") == "test-key"
            started.set()
            if not resume.wait(5):
                pytest.fail('Test did not release the mocked lookup')
            return server.open(request, timeout=timeout)

    monkeypatch.setitem(app.config, 'MWS_CREDENTIAL_ENCRYPTION_KEY', 'ab' * 32)
    monkeypatch.setattr(vt_assessment, 'build_opener', lambda *_: DelayedResponse())
    client, cid, post = setup()
    api_uid, headers = make_user('vt-api-user')
    base = f'/cases/{cid}/indicators'
    api_path = '/api/v1' + base + '/vt-assessment'
    assert post(base, revision='0', rows=json.dumps(
        [['sha256', SHA256, ''], ['sha256', 'd' * 64, '']]
    )).status_code == 200
    assert client.get(api_path).status_code == 401
    assert client.post(api_path, headers=headers).status_code == 403
    with app.app_context(), db():
        db().execute("UPDATE cases SET tlp='TLP:CLEAR' WHERE id=?", (cid,))
    with client.session_transaction() as session:
        session.update(uid=api_uid, version=1)
    save_feature(post, 'test-key')
    try:
        first = client.post(api_path, headers=headers)
        assert first.status_code == 202
        assert started.wait(5)
        second = client.post(api_path, headers=headers)
        assert second.status_code == 202
        assert first.json['id'] == second.json['id']
    finally:
        resume.set()
    job = wait_for_assessment(client, api_path, headers=headers)['assessment']
    assert job['status'] == 'failed'
    assert job['processed'] == 1 and job['errors'] == 1
    assert job['error_details'] == [{'message': 'VirusTotal API quota or rate limit exceeded.', 'count': 1}]
    assert 'cooldown' in job['message']
    assert server.requests == [('GET', 'files/' + SHA256)]



def test_disabling_feature_stops_further_worker_requests(monkeypatch):
    from threading import Event

    started = Event()
    resume = Event()
    calls = []

    class DelayedResponse:
        def open(self, request, *, timeout):
            calls.append(request.full_url)
            started.set()
            if not resume.wait(5):
                raise TimeoutError()
            return io.BytesIO(b'{"data":{"attributes":{}}}')

    monkeypatch.setitem(app.config, 'MWS_CREDENTIAL_ENCRYPTION_KEY', 'ab' * 32)
    monkeypatch.setenv('MWS_VT_REQUEST_INTERVAL', '1')
    monkeypatch.setattr(vt_assessment, 'build_opener', lambda *_: DelayedResponse())
    client, cid, post = setup()
    save_feature(post, 'test-key')
    base = f'/cases/{cid}/indicators'
    path = base + '/vt-assessment'
    with app.app_context(), db():
        db().execute("UPDATE cases SET tlp='TLP:CLEAR' WHERE id=?", (cid,))
    assert post(base, revision='0', rows=json.dumps(
        [['sha256', SHA256, ''], ['sha256', 'd' * 64, '']]
    )).status_code == 200
    try:
        assert post(path).status_code == 202
        assert started.wait(5)
        assert post('/account/features/virustotal', enabled='0').status_code == 303
    finally:
        resume.set()
    for _ in range(100):
        with app.app_context():
            job = db().execute('SELECT status, message FROM vt_assessments WHERE case_id=?', (cid,)).fetchone()
        if job['status'] == 'failed':
            break
        time.sleep(0.05)
    assert job['status'] == 'failed'
    assert 'Enable VirusTotal Assessment' in job['message']
    assert len(calls) == 1



@pytest.mark.parametrize('tlp', METADATA)
def test_assessment_and_retry_for_each_case_classification(monkeypatch, tlp):
    server = VirusTotal()
    server.errors['files/' + SHA256] = (503, {})
    monkeypatch.setitem(app.config, 'MWS_CREDENTIAL_ENCRYPTION_KEY', 'ab' * 32)
    monkeypatch.setenv('MWS_VT_REQUEST_INTERVAL', '1')
    monkeypatch.setattr(vt_assessment, 'build_opener', lambda *_: server)
    client, cid, post = setup()
    save_feature(post, 'fixture-key')
    base = f'/cases/{cid}/indicators'
    path = base + '/vt-assessment'
    with app.app_context(), db():
        db().execute('UPDATE cases SET tlp=? WHERE id=?', (tlp, cid))
    assert post(base, revision='0', rows=json.dumps(
        [['sha256', SHA256, 'Private indicator description']]
    )).status_code == 200
    assert client.get(path).json['disabled_reason'] is None
    assert post(path).status_code == 202
    first = wait_for_assessment(client, path)['assessment']
    assert first['errors'] == 1
    server.errors.clear()
    assert post(path).status_code == 202
    retry = wait_for_assessment(client, path)['assessment']
    assert retry['id'] != first['id']
    assert retry['status'] == 'completed' and retry['matches'] == 1
    assert server.requests == [('GET', 'files/' + SHA256)] * 2
    with app.app_context():
        assert db().execute('SELECT tlp FROM cases WHERE id=?', (cid,)).fetchone()[0] == tlp
        assert db().execute("SELECT COUNT(*) FROM audit WHERE action LIKE 'VirusTotal assessment completed%'").fetchone()[0] == 2
        db().execute("DELETE FROM role_permissions WHERE role_name='User' AND permission='cases:read'")
        db().commit()
    assert post(path).status_code == 403
    assert len(server.requests) == 2


@pytest.mark.parametrize(('error', 'proxied', 'message'), [
    (OSError('fixture-private-data'), False, 'network connection'),
    (OSError('fixture-private-data'), True, 'configured proxy'),
    (TimeoutError('fixture-private-data'), False, 'timed out'),
    (RuntimeError('fixture-private-data'), False, 'internal VirusTotal integration error'),
])
def test_sanitized_transport_failure(monkeypatch, caplog, error, proxied, message):
    class BrokenOpener:
        def open(self, request, *, timeout):
            raise error

    monkeypatch.setattr(vt_assessment, 'getproxies', lambda: {'https': 'http://proxy'} if proxied else {})
    monkeypatch.setattr(vt_assessment, 'proxy_bypass', lambda _: False)
    monkeypatch.setattr(vt_assessment, 'build_opener', BrokenOpener)
    result, _ = vt_assessment.lookup(None, 'fixture-key', ('domains', 'private-indicator.example'))
    assert message in result['message']
    assert type(error).__name__ in caplog.text
    assert 'fixture-private-data' not in caplog.text
    assert 'private-indicator.example' not in caplog.text
    assert 'fixture-key' not in caplog.text


def test_tls_failures_and_malformed_reports_are_distinct(monkeypatch):
    import ssl
    from urllib.error import URLError

    class Provider:
        def open(self, request, *, timeout):
            raise URLError(ssl.SSLCertVerificationError('fixture certificate error'))

    result, _ = vt_assessment.lookup(Provider(), 'fixture-key', ('domains', 'example.com'))
    assert result['message'] == 'VirusTotal SSL certificate verification failed.'
    monkeypatch.setenv('REQUESTS_CA_BUNDLE', '/missing/fixture.pem')
    result, _ = vt_assessment.lookup(None, 'fixture-key', ('domains', 'example.com'))
    assert 'certificate trust could not be configured' in result['message']

    class Malformed:
        def open(self, request, *, timeout):
            return io.BytesIO(b'{"data":{"attributes":[]}}')

    result, _ = vt_assessment.lookup(Malformed(), 'fixture-key', ('domains', 'example.com'))
    assert 'invalid report response' in result['message']


@pytest.mark.parametrize('case', [str.lower, str.upper])
def test_opener_uses_environment_proxies_and_verified_ca(monkeypatch, case):
    import ssl
    import urllib.request
    import certifi

    for name in ('REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE', 'SSL_CERT_FILE',
                 'http_proxy', 'https_proxy', 'no_proxy', 'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(case('https_proxy'), 'http://fixture.proxy:8080')
    monkeypatch.setenv(case('http_proxy'), 'http://fixture.proxy:8081')
    monkeypatch.setenv(case('no_proxy'), 'example.test')
    monkeypatch.setenv('SSL_CERT_FILE', certifi.where())
    opener = vt_assessment.build_opener()
    handlers = {type(handler): handler for handler in opener.handlers}
    assert handlers[urllib.request.ProxyHandler].proxies['https'] == 'http://fixture.proxy:8080'
    assert handlers[urllib.request.ProxyHandler].proxies['http'] == 'http://fixture.proxy:8081'
    assert urllib.request.proxy_bypass('example.test')
    context = handlers[urllib.request.HTTPSHandler]._context
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


def test_safe_provider_error_code_logging(caplog):
    class Provider:
        def open(self, request, *, timeout):
            payload = json.dumps({'error': {'code': code, 'message': 'private-provider-message'}}).encode()
            raise HTTPError(request.full_url, 401, 'private-provider-message', {}, io.BytesIO(payload))

    for code, expected in [('WrongCredentialsError', 'WrongCredentialsError'), ('private-unknown-code', 'None')]:
        caplog.clear()
        result, _ = vt_assessment.lookup(Provider(), 'private-test-key', ('domains', 'private.example'))
        assert result['message'] == 'VirusTotal rejected the configured API key.'
        assert f'api_error={expected}' in caplog.text
        assert 'status=401' in caplog.text
        assert all(value not in caplog.text for value in (
            'private-provider-message', 'private-unknown-code', 'private-test-key', 'private.example',
        ))


def test_response_read_timeout():
    class SlowResponse(io.BytesIO):
        def read(self, *args):
            raise TimeoutError()

    class Provider:
        def open(self, request, *, timeout):
            return SlowResponse()

    result, _ = vt_assessment.lookup(Provider(), 'fixture-key', ('domains', 'example.com'))
    assert result['message'] == 'The connection to VirusTotal timed out.'


def test_persistent_statuses_reassessment_and_portable_round_trip(monkeypatch):
    server = VirusTotal()
    monkeypatch.setitem(app.config, 'MWS_CREDENTIAL_ENCRYPTION_KEY', 'ab' * 32)
    monkeypatch.setenv('MWS_VT_REQUEST_INTERVAL', '1')
    monkeypatch.setattr(vt_assessment, 'build_opener', lambda *_: server)
    client, cid, post = setup()
    save_feature(post, 'fixture-key')
    base = f'/cases/{cid}/indicators'
    path = base + '/vt-assessment'
    reports = base + '/vt-reports'
    assert post(base, revision='0', rows=json.dumps([['domain', 'example.com', '']])).status_code == 200
    assert post(path).status_code == 409
    assert server.requests == []
    sections = [
        {'id': 'default', 'title': 'First', 'description': '',
         'rows': [['sha256', SHA256.upper(), ''], ['sha256', 'broken', ''], ['url', 'https://example.com', '']]},
        {'id': 'second', 'title': 'Second', 'description': '',
         'rows': [['sha256', ' ' + SHA256 + ' ', 'duplicate']]},
    ]
    saved = post(base, revision='1', sections=json.dumps(sections)).json
    first, invalid, unsupported = [item['id'] for item in saved['sections'][0]['row_meta']]
    second = saved['sections'][1]['row_meta'][0]['id']
    initial = client.get(reports).json['integrations']
    assert initial[first]['status'] == 'not_assessed'
    assert initial[invalid]['status'] == 'invalid'
    assert unsupported not in initial

    server.errors['files/' + SHA256] = (404, {})
    assert post(path).status_code == 202
    result = wait_for_assessment(client, path)
    assert result['assessment']['unique_not_found'] == 1
    assert result['assessment']['invalid'] == 1
    assert result['assessment']['unsupported'] == 1
    assert server.requests == [('GET', 'files/' + SHA256)]
    with app.app_context():
        service = app.extensions['case_sync']
        meta = service.metadata(cid)
        portable = service.validate(meta)[7]
        assert len(portable) == 2
        restored = db().execute(
            "INSERT INTO cases(number,name,created,stage) VALUES('STATUS-RESTORE','Restored','2026',1)"
        ).lastrowid
        vt_assessment.restore_reports(db(), restored, portable)
        assert vt_assessment.export_reports(db(), restored, meta['indicators']['sections']) == meta['vt_indicator_reports']
        db().rollback()
    current = client.get(reports).json['integrations']
    for identifier in (first, second):
        assert current[identifier]['status'] == 'not_found'
        assert current[identifier]['url'] is None

    del server.errors['files/' + SHA256]
    assert post(path).status_code == 202
    found = wait_for_assessment(client, path)['integrations'][first]
    assert found['status'] == 'found' and found['sha256'] == SHA256
    assert found['url'].endswith(SHA256)
    server.errors['files/' + SHA256] = (503, {})
    assert post(path).status_code == 202
    failed = wait_for_assessment(client, path)['integrations'][first]
    assert failed['status'] == 'failed'
    assert failed['url'] == found['url']
    assert failed['availability'] == found['availability']
    assert failed['message'] == 'VirusTotal returned a service error.'
    assert client.get(base).json['rows'] == saved['rows']


def test_additive_migration_preserves_legacy_report_rows():
    import sqlite3

    connection = sqlite3.connect(':memory:')
    connection.row_factory = sqlite3.Row
    connection.executescript("""
        CREATE TABLE vt_indicator_reports(
            case_id INTEGER, indicator_id TEXT, observable TEXT, report TEXT, assessed TEXT, actor TEXT,
            PRIMARY KEY(case_id,indicator_id,observable)
        );
        INSERT INTO vt_indicator_reports VALUES(1,'legacy','observable','report','timestamp','analyst');
    """)
    vt_assessment.initialize(connection)
    assert tuple(connection.execute('SELECT * FROM vt_indicator_reports').fetchone()) == (
        1, 'legacy', 'observable', 'report', 'timestamp', 'analyst', None,
    )
    vt_assessment.initialize(connection)
