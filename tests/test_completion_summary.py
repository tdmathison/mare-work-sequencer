import hashlib
import html
import io
import json
import re
import sqlite3
import zipfile

from docx import Document
import pytest
from werkzeug.http import parse_options_header

from app import app, case, db, ensure_package, run
from case_tlp import METADATA
from completion_summary import append_filename, normalize_destination, folders, recorded
from installation_backup import restore_installation
from sync_helpers import other_destination
from test_api import make_user
from test_backups import setup_backup_case
from test_base_path import mount  # noqa: F401
from test_malware_families import make_backup


def preview(response):
    match = re.search(r'<textarea id="completion-summary-preview"[^>]*>(.*?)</textarea>', response.text, re.S)
    assert match
    return html.unescape(match[1])


@pytest.mark.parametrize('destination', [
    'https://user:pass@example.test/base',
    'https://example.test/base?view=abc',
    'https://example.test/base#section',
    'https://example.test/a/%2e%2e/base',
    'https://example.test/a/%2e%2e%2fbase',
    'https://',
    'http:/example.test',
    'javascript:alert(1)',
    'data:text/html,test',
    'vbscript:msgbox(1)',
    'file://server/share',
    r'\\server',
    '/tmp/bad\npath',
])
def test_reject_unsupported_destinations(destination):
    with pytest.raises(ValueError):
        normalize_destination(destination)


@pytest.mark.parametrize(('destination', 'expected'), [
    ('http://example.test', 'http://example.test/%E9%9B%AA%20%23%2050%25%20%26.pdf'),
    ('https://[::1]:8443/Reports/', 'https://[::1]:8443/Reports/%E9%9B%AA%20%23%2050%25%20%26.pdf'),
    ('https://example.test/Shared Documents/雪/%23%25%20/R&D&20/100%/',
     'https://example.test/Shared%20Documents/%E9%9B%AA/%23%25%20/R&D&20/100%25/%E9%9B%AA%20%23%2050%25%20%26.pdf'),
    ('https://example.test/Forms/Archive.aspx/', 'https://example.test/Forms/Archive.aspx/%E9%9B%AA%20%23%2050%25%20%26.pdf'),
    ('\\\\server\\Team Reports\\R&D #1\\', r'\\server\Team Reports\R&D #1\雪 # 50% &.pdf'),
    ('C:\\Team Reports\\R&D #1\\', r'C:\Team Reports\R&D #1\雪 # 50% &.pdf'),
    ('C:/Team Reports/R&D #1/', 'C:/Team Reports/R&D #1/雪 # 50% &.pdf'),
    ('C:Reports', r'C:Reports\雪 # 50% &.pdf'),
    ('C:', 'C:雪 # 50% &.pdf'),
    (r'relative\Reports', r'relative\Reports\雪 # 50% &.pdf'),
    ('/mnt/Team Reports/R&D #1/', '/mnt/Team Reports/R&D #1/雪 # 50% &.pdf'),
    ('/mnt/reports%20/', '/mnt/reports%20/雪 # 50% &.pdf'),
    ('/', '/雪 # 50% &.pdf'),
    ('relative reports', 'relative reports/雪 # 50% &.pdf'),
])
def test_destination_and_filename_encoding(destination, expected):
    normalized = normalize_destination(destination)
    assert normalize_destination(normalized) == normalized
    assert append_filename(normalized, '雪 # 50% &.pdf') == expected


def test_settings_and_completed_case_at_mount(mount):
    admin, _ = make_user('summary-admin')
    analyst, _ = make_user('summary-analyst', 'User')
    with app.app_context():
        cid = run("INSERT INTO cases(number,name,created,stage) VALUES('CASE-1','20261209: Exact title','2026',3)").lastrowid
        ensure_package(cid)
    client = app.test_client()
    base = 'http://localhost' + mount + '/'
    path = f'/cases/{cid}?tab=review'
    assert client.get(path, base_url=base).status_code == 302

    def sign_in(uid):
        with client.session_transaction(base_url=base) as session:
            session.update(uid=uid, version=1, csrf='summary')

    sign_in(admin)
    response = client.get(path, base_url=base)
    assert preview(response).splitlines() == [
        "=== MARE CASE COMPLETION NOTICE ===", "",
        'Case number: CASE-1', 'Case title: 20261209: Exact title',
        'Impact: Unknown / not assessed', 'TLP: TLP:AMBER',
        'PDF Report: Not configured', 'MIP Package: Not configured',
    ]
    assert f'{mount}/settings/general#completion-destinations' in response.text
    assert re.search(r'data-completion-copy\s+disabled', response.text)
    destination = 'https://example.test/sites/Shared%20Documents'
    settings = dict(csrf='summary', completion_pdf_folder=destination, completion_mip_folder=destination+'/')
    response = client.post('/settings/completion-destinations', data=settings, base_url=base)
    assert response.location == f'{mount}/settings/general#completion-destinations'
    settings['completion_pdf_folder'] += '?view=1'
    client.post('/settings/completion-destinations', data=settings, base_url=base)
    sign_in(analyst)
    assert client.post('/settings/completion-destinations', data=settings, base_url=base).status_code == 403
    response = client.get(path, base_url=base)
    assert 'Open Settings → General' not in response.text
    assert preview(response).count(destination + '/') == 2
    assert 'uses an expected filename' in response.text
    assert client.post(f'/cases/{cid}', data={'csrf': 'summary', 'name': 'Draft'}, base_url=base).status_code == 409
    with app.app_context():
        run("DELETE FROM role_permissions WHERE role_name='User' AND permission='cases:read'")
    assert 'Copy summary' not in client.get(path, base_url=base).text
    sign_in(admin)
    with app.app_context():
        run('UPDATE cases SET stage=2 WHERE id=?', (cid,))
    assert 'Copy summary' not in client.get(path, base_url=base).text


def test_download_filename_freshness_and_backup_round_trips(tmp_path):
    client, cid, uid, post = setup_backup_case()
    _, headers = make_user('completion-api')
    path = f'/cases/{cid}'
    with app.app_context():
        run("UPDATE users SET role='Administrator' WHERE id=?", (uid,))
        run("UPDATE cases SET name='20261209: SentinelOne 雪 & Pulse',external_system='XSIAM',external_number='130355' WHERE id=?", (cid,))
    docx = io.BytesIO()
    Document().save(docx)
    docx.seek(0)
    assert post(path + '/final-report', report=(docx, 'edited.docx')).status_code == 200
    assert post('/settings/completion-destinations',
                completion_pdf_folder='https://example.test/sites/Reports/%23Released',
                completion_mip_folder=r'\\server\Team MIPs\R&D #1').status_code == 302
    standard = post(path + '/archive', archive_type='standard', acknowledge='1')
    assert standard.status_code == 200
    with app.app_context():
        assert recorded(case(cid))['mip']['filename'] == parse_options_header(
            standard.headers['Content-Disposition'])[1]['filename']
    standard = client.post(f'/api/v1/cases/{cid}/archive', headers=headers,
                           json={'archive_type': 'standard', 'acknowledge': True, 'include_samples': True})
    assert standard.status_code == 200
    assert '-MAL.zip' in standard.headers['Content-Disposition']
    assert post(path + '/archive', archive_type='raw', acknowledge='1').status_code == 200
    pdf = client.get(f'/api/v1/cases/{cid}/report/download?format=pdf', headers=headers)
    assert pdf.status_code == 200
    filenames = {kind: parse_options_header(download.headers['Content-Disposition'])[1]['filename']
                 for kind, download in [('pdf', pdf), ('mip', standard)]}
    with app.app_context():
        run('UPDATE cases SET stage=3 WHERE id=?', (cid,))
        run("INSERT INTO history(case_id,stage,outcome,created) VALUES(?,2,'Done','2026-12-10')", (cid,))
        exports = recorded(case(cid))
    result = client.get(path)
    assert 'Open PDF Report' in result.text
    assert 'Open MIP Package' not in result.text
    assert 'Regeneration may be required' not in result.text
    assert 'uses an expected filename' not in result.text
    assert preview(result).splitlines() == [
        "=== MARE CASE COMPLETION NOTICE ===", "",
        'Case number: SOURCE-01 | XSIAM: 130355', 'Case title: 20261209: SentinelOne 雪 & Pulse',
        'Impact: Unknown / not assessed', 'TLP: TLP:AMBER',
        'PDF Report: ' + append_filename('https://example.test/sites/Reports/%23Released', filenames['pdf']),
        'MIP Package: ' + append_filename(r'\\server\Team MIPs\R&D #1', filenames['mip']),
    ]
    assert post(path, operation='impact', impact_no_known='1', ajax='1').json['impact_no_known'] == 1
    result = client.get(path)
    assert 'Impact: No known impact' in preview(result)
    assert result.text.count('Regeneration may be required') == 2
    for tlp in METADATA:
        with app.app_context():
            run('UPDATE cases SET tlp=? WHERE id=?', (tlp, cid))
        assert f'TLP: {tlp}' in preview(client.get(path)).splitlines()
    for kind in ('detection', 'discovery', 'both'):
        saved = 'A lengthy assessment. ' * 30
        assert post(path, operation='impact', impact_confirmed='1', impact_type=kind, impact_summary=saved, ajax='1').status_code == 200
        assert preview(client.get(path)).splitlines()[4].endswith('…')
        with app.app_context():
            assert case(cid)['impact_summary'] == saved.strip()
    raw = post(path + '/backup')
    assert raw.status_code == 200
    other_destination()
    post('/import-export/import-raw', backup=(io.BytesIO(raw.data), 'roundtrip.zip'))
    with app.app_context():
        restored = db().execute('SELECT * FROM cases WHERE id>? ORDER BY id DESC', (cid,)).fetchone()
        assert restored and recorded(restored) == exports

    with app.app_context():
        from malware_families import initialize
        from family_reports import initialize as initialize_reports
        initialize(db())
        initialize_reports(db())
    installation = tmp_path / 'installation.zip'
    installation.write_bytes(make_backup(client))
    target = tmp_path / 'restored'
    restore_installation(installation, target)
    with sqlite3.connect(target / 'workflow.sqlite3') as connection:
        connection.row_factory = sqlite3.Row
        assert folders(connection) == {'pdf': 'https://example.test/sites/Reports/%23Released',
                                       'mip': r'\\server\Team MIPs\R&D #1'}
        assert recorded(connection.execute('SELECT * FROM cases WHERE id=?', (cid,)).fetchone()) == exports


def test_pre_summary_installation_backup_upgrades_additively(tmp_path):
    from backup_workspace import schema
    from family_reports import initialize as initialize_reports
    from malware_families import initialize

    client, cid, uid, _ = setup_backup_case()
    with app.app_context():
        run("UPDATE users SET role='Administrator' WHERE id=?", (uid,))
        initialize(db())
        initialize_reports(db())
        expected_case_schema = schema(db())['table cases']

    old_zip = tmp_path / 'older.zip'
    old_db = tmp_path / 'older.sqlite3'
    with zipfile.ZipFile(io.BytesIO(make_backup(client))) as source:
        old_db.write_bytes(source.read('data/workflow.sqlite3'))
        with sqlite3.connect(old_db) as connection:
            connection.execute('DROP TRIGGER sync_dirty_delivery_exports')
            connection.execute('DROP TRIGGER sync_dirty_case_impact_assessment')
            connection.execute('ALTER TABLE cases DROP COLUMN delivery_exports')
            connection.execute('ALTER TABLE cases DROP COLUMN impact_no_known')
        database = old_db.read_bytes()
        manifest = json.loads(source.read('installation.json'))
        manifest['files']['data/workflow.sqlite3'] = {
            'size': len(database), 'sha256': hashlib.sha256(database).hexdigest(),
        }
        rewritten = {'data/workflow.sqlite3': database, 'installation.json': json.dumps(manifest).encode()}
        with zipfile.ZipFile(old_zip, 'w') as target:
            for member in source.infolist():
                data = rewritten[member.filename] if member.filename in rewritten else source.read(member)
                target.writestr(member, data)

    restored = tmp_path / 'older-restored'
    restore_installation(old_zip, restored)
    with sqlite3.connect(restored / 'workflow.sqlite3') as connection:
        connection.row_factory = sqlite3.Row
        assert schema(connection)['table cases'] == expected_case_schema
        row = connection.execute('SELECT * FROM cases WHERE id=?', (cid,)).fetchone()
        assert not row['impact_no_known'] and recorded(row) == {}
        assert folders(connection) == {'pdf': '', 'mip': ''}


@pytest.mark.parametrize('destination', ['', 'http://example.test/deliveries', r'\\server\share', '/mnt/Case exports'])
def test_report_generation_independent_of_summary(destination, monkeypatch, mount):
    import report_routes
    from reporting import TOKENS

    uid, _ = make_user('report-completion-admin')
    with app.app_context():
        cid = run("""INSERT INTO cases(number,name,created,stage,tlp)
                     VALUES('REPORT-1','20261209: Test template','2026',1,'TLP:RED')""").lastrowid
        root = ensure_package(cid)
    base = 'http://localhost' + mount + '/'
    client = app.test_client()
    with client.session_transaction(base_url=base) as session:
        session.update(uid=uid, version=1, csrf='summary')

    def post(path, **data):
        return client.post(path, data={'csrf': 'summary', **data}, base_url=base)

    if destination:
        assert post('/settings/completion-destinations', completion_pdf_folder=destination,
                    completion_mip_folder=destination).status_code == 302

    template = Document()
    template.sections[0].header.paragraphs[0].text = 'Original header'
    template.sections[0].footer.paragraphs[0].text = 'Original footer'
    for key, label in TOKENS.items():
        template.add_heading(label, 1)
        template.add_paragraph('{{ ' + key + ' }}')
    source = io.BytesIO()
    template.save(source)
    source.seek(0)
    assert post('/account/templates', template=(source, 'template.docx')).status_code == 302

    class InlineThread:
        def __init__(self, target, args, **kwargs):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(report_routes.threading, 'Thread', InlineThread)
    converted = []

    def convert(source, target):
        converted.append(source.read_bytes())
        target.write_bytes(b'%PDF-1.4\n%%EOF\n')

    monkeypatch.setattr(report_routes, 'convert_docx_to_pdf', convert)
    case_path = f'/cases/{cid}'
    opened = client.get(case_path, base_url=base)
    assert 'Copy summary' not in opened.text
    assert 'Generate Word Report' in opened.text

    # An optional delivery fingerprint failure cannot prevent authors from generating.
    if not destination:
        def fail_inputs(*args):
            raise OSError('Delivery fingerprint unavailable')
        monkeypatch.setattr('completion_summary.input_fingerprint', fail_inputs)

    result = post(case_path + '/generate-report', executive_summary='Generated content')
    assert result.status_code == 202, result.text
    status = client.get(case_path + '/report-job', base_url=base).json
    assert status['job']['status'] == 'completed', status
    word = root / status['report_path']
    assert converted == [word.read_bytes()]
    doc = Document(word)
    assert doc.sections[0].header.paragraphs[0].text == 'Original header'
    assert doc.sections[0].footer.paragraphs[0].text == 'Original footer'
    assert 'Generated content' in [paragraph.text for paragraph in doc.paragraphs]
    assert all('TLP:' not in paragraph.text for paragraph in doc.paragraphs)
    assert word.with_suffix('.pdf').is_file()

    def fail_conversion(*args):
        raise ValueError('PDF conversion failed. Check LibreOffice and retry.')

    monkeypatch.setattr(report_routes, 'convert_docx_to_pdf', fail_conversion)
    result = post(case_path + '/generate-report', executive_summary='Different content', previous='overwrite')
    assert result.status_code == 202
    status = client.get(case_path + '/report-job', base_url=base).json
    assert status['job']['status'] == 'failed'
    assert 'Check LibreOffice' in status['job']['messages'][-1]
    assert word.read_bytes() == converted[0]
    assert post(case_path + '/generate-report', executive_summary='Retry', previous='overwrite',
                generate_pdf='0').status_code == 202
    assert client.get(case_path + '/report-job', base_url=base).json['job']['status'] == 'completed'

    with app.app_context():
        run('UPDATE cases SET stage=3 WHERE id=?', (cid,))
    assert 'Copy summary' in client.get(case_path, base_url=base).text
    assert post(case_path + '/generate-report', executive_summary='Locked').status_code == 409

    def fail_summary(*args):
        raise ValueError('Summary unavailable')

    monkeypatch.setattr('completion_summary.summary', fail_summary)
    page = client.get(case_path, base_url=base)
    assert page.status_code == 200
    assert 'The completion summary could not be loaded' in page.text
    assert 'Download Standard MIP Archive' in page.text
    assert post(case_path + '/archive', archive_type='standard', acknowledge='1').status_code == 200
