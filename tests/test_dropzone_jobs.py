import hashlib
import io
import json
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app import app, db
from dropzone_jobs import Cancelled, ProviderError, verified_receipt
from test_dropzone import ADDRESS, PREFIX
from test_indicators import setup
from user_features import MASTER_KEY

FIRST = 'a' * 64
SECOND = 'b' * 64


def workspace(monkeypatch):
    monkeypatch.setenv('MWS_DROPZONE_APPROVED_URLS', ADDRESS)
    monkeypatch.setitem(app.config, MASTER_KEY, 'ab' * 32)
    client, cid, post = setup()
    with app.app_context(), db() as connection:
        connection.execute("INSERT OR IGNORE INTO role_permissions VALUES('User','samples:export')")
    assert post(PREFIX, enabled='1').status_code == 303
    assert post(PREFIX + '/settings', operation='save', address=ADDRESS,
                api_token='fixture-token').status_code == 303
    assert post('/account/features/virustotal', enabled='1').status_code == 303
    assert post('/account/features/virustotal/credential', operation='save', api_key='vt-fixture-key').status_code == 303
    endpoint = f'/cases/{cid}/indicators'
    rows = [['sha256', FIRST, ''], ['filename|sha256', 'a.txt|' + FIRST, ''], ['sha256', SECOND, '']]
    saved = post(endpoint, revision='0', rows=json.dumps(rows)).json
    with app.app_context(), db() as connection:
        connection.executemany("""
            INSERT INTO vt_indicator_reports(case_id,indicator_id,observable,report,assessed,actor)
            VALUES(?,?,?,?,?,?)
        """, [(cid, meta['id'], json.dumps(['files', hash_string]),
               'https://www.virustotal.com/gui/file/' + hash_string, '2026-01-01T00:00:00Z', 'fixture')
              for meta, hash_string in zip(saved['sections'][0]['row_meta'], (FIRST, FIRST, SECOND))])
    return client, f'/cases/{cid}/dropzone/jobs', post


def wait(client, path, state):
    for _ in range(150):
        result = client.get(path).json
        if result['jobs'] and result['jobs'][0]['state'] == state:
            return result['jobs'][0]
        time.sleep(0.03)
    raise AssertionError(f'No {state} job')


class SyntheticProvider:
    def __init__(self):
        self.paths = []

    def ready(self):
        return True

    def authorize(self, user_id, case_id, destination, sha256):
        assert user_id and case_id and destination == ADDRESS

    def transfer(self, destination, sha256, workspace, cancelled):
        artifact = workspace / 'fixture.txt'
        assert workspace.stat().st_mode & 0o777 == 0o700
        self.paths.append(workspace)
        artifact.write_bytes(b'harmless synthetic fixture')
        digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
        return digest, {'id': 'c' * 32, 'sha256': digest if sha256 == FIRST else 'd' * 64,
                        'is_archived': True, 'public_download_path': '/d/private-capability',
                        'archive_password': 'private-password'}


def request_data(*hashes):
    return dict(confirmed='1', request_id=uuid.uuid4().hex, destination=ADDRESS, sha256=list(hashes))


@pytest.mark.parametrize('receipt', [
    None,
    {},
    {'id': 'invalid', 'sha256': FIRST, 'is_archived': True},
    {'id': 'c' * 32, 'sha256': SECOND, 'is_archived': True},
    {'id': 'c' * 32, 'sha256': FIRST, 'is_archived': False},
    {'id': 'c' * 32, 'sha256': FIRST},
])
def test_incomplete_or_invalid_receipt_is_rejected(receipt):
    with pytest.raises(ProviderError, match='invalid upload receipt'):
        verified_receipt(FIRST, receipt)



def test_no_production_provider_and_explicit_confirmation(monkeypatch):
    client, path, post = workspace(monkeypatch)
    adapter = SyntheticProvider()
    monkeypatch.setitem(app.extensions, 'dropzone_test_provider', adapter)
    monkeypatch.setitem(app.config, 'TESTING', False)
    assert post(path, **request_data(FIRST)).status_code == 503
    assert client.get(path).json['jobs'] == []
    assert adapter.paths == []
    monkeypatch.setitem(app.config, 'TESTING', True)
    assert post(path, **{**request_data(FIRST), 'confirmed': '0'}).status_code == 400
    assert post(path, **request_data('e' * 64)).status_code == 409
    assert post(PREFIX + '/settings', operation='remove_token').status_code == 303
    assert post(path, **request_data(FIRST)).status_code == 403
    assert post(PREFIX, enabled='0').status_code == 303
    assert post(path, **request_data(FIRST)).status_code == 403


def test_mixed_outcomes_duplicate_metadata_and_cleanup(monkeypatch):
    client, path, post = workspace(monkeypatch)
    adapter = SyntheticProvider()
    monkeypatch.setitem(app.config, 'TESTING', True)
    monkeypatch.setitem(app.extensions, 'dropzone_test_provider', adapter)
    data = request_data(FIRST, FIRST, SECOND)
    response = post(path, **data)
    assert response.status_code == 202
    job = wait(client, path, 'Completed')
    good, failed = job['files']
    assert good['state'] == 'Completed' and good['file_id'] == 'c' * 32
    assert len(good['indicator_ids']) == 2
    assert failed['state'] == 'Failed' and 'invalid upload receipt' in failed['error']
    assert all(not scratch.exists() for scratch in adapter.paths)
    assert post(path, **data).json['existing'] == [job['id']]
    assert post(path, **request_data(FIRST)).json['existing'] == [job['id']]
    with app.app_context():
        records = [tuple(row) for row in db().execute('SELECT sha256,artifact_sha256,file_id FROM dz_items')]
        assert records[0][0] != records[0][1]
        audit = '\n'.join(row[0] for row in db().execute("SELECT action FROM audit WHERE action LIKE 'DropZone%'"))
        assert 'duplicate' in audit and 'file completed' in audit and 'file failed' in audit
    combined = str(job) + str(records) + audit
    assert all(secret not in combined for secret in ('private-capability', 'private-password', 'fixture-token', 'mws-dz-'))
    backup = post(path.removesuffix('/dropzone/jobs') + '/backup')
    assert backup.status_code == 200
    with zipfile.ZipFile(io.BytesIO(backup.data)) as archive:
        for entry in archive.namelist():
            contents = archive.read(entry)
            assert all(value.encode() not in contents for value in
                       (job['id'], 'private-capability', 'private-password', 'fixture-token', 'harmless synthetic fixture'))

    def unexpected(destination, sha256, scratch, cancelled):
        adapter.paths.append(scratch)
        (scratch / 'unexpected.txt').write_text('harmless synthetic fixture')
        raise RuntimeError('private-diagnostic')

    monkeypatch.setattr(adapter, 'transfer', unexpected)
    assert post(path, **request_data(SECOND)).status_code == 202
    retry = wait(client, path, 'Failed')
    assert 'Unexpected integration failure' in retry['files'][0]['error']
    assert 'private-diagnostic' not in str(retry)
    assert all(not scratch.exists() for scratch in adapter.paths)


def test_cancellation_cleans_up_and_interruption_blocks_unsafe_retry(monkeypatch):
    client, path, post = workspace(monkeypatch)

    class Waiting(SyntheticProvider):
        def transfer(self, destination, sha256, workspace, cancelled):
            self.paths.append(workspace)
            (workspace / 'fixture').write_text('synthetic')
            for _ in range(100):
                if cancelled():
                    raise Cancelled()
                time.sleep(.02)
            raise ProviderError('network')

    adapter = Waiting()
    monkeypatch.setitem(app.config, 'TESTING', True)
    monkeypatch.setitem(app.extensions, 'dropzone_test_provider', adapter)
    other_client = app.test_client()
    with client.session_transaction() as session:
        session_data = dict(session)
    with other_client.session_transaction() as session:
        session.update(session_data)
    simultaneous = Barrier(2)

    def submit(active_client):
        simultaneous.wait(timeout=5)
        return active_client.post(path, data={'csrf': 'ioc-token', **request_data(FIRST)})

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = sorted(pool.map(submit, (client, other_client)), key=lambda response: response.status_code)
    duplicate, created = responses
    assert (duplicate.status_code, created.status_code) == (200, 202)
    started = created.json['id']
    assert duplicate.json['existing'] == [started]
    wait(client, path, 'Processing')
    assert post(path, **request_data(FIRST)).json['existing'] == [started]
    assert post(path + '/' + started + '/cancel').status_code == 202
    cancelled = wait(client, path, 'Cancelled')
    assert cancelled['files'][0]['state'] == 'Cancelled'
    assert all(not scratch.exists() for scratch in adapter.paths)

    interrupted = post(path, **request_data(SECOND)).json['id']
    wait(client, path, 'Processing')
    with app.app_context(), db() as connection:
        connection.execute('UPDATE dz_jobs SET updated=0 WHERE id=?', (interrupted,))
    job = wait(client, path, 'Interrupted')
    assert job['files'][0]['state'] == 'Interrupted'
    assert post(path, **request_data(SECOND)).json['existing'] == [interrupted]
    for _ in range(100):
        if all(not scratch.exists() for scratch in adapter.paths):
            break
        time.sleep(.02)
    assert all(not scratch.exists() for scratch in adapter.paths)
