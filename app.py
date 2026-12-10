import completion_summary
import case_tlp
from base_path import app_url
from case_queries import CASE_QUERY, CASE_ELIGIBILITY, inventory, inventory_total
from settings_navigation import legacy_redirect, saved_destination, register_settings
from tagging import register_tags, assignments as tag_assignments, case_filter, prototype as tag_prototype
from indicators import register_indicators
from vt_assessment import register_vt_assessment
from dropzone import FEATURE as DROPZONE, register_dropzone
from user_features import MASTER_KEY, enabled as feature_enabled, register_user_features
from api import register_api
from backups import register_backups
from report_routes import register_reporting
from report_assets import register_assets
from analyst_tools import register_tools
from mip_search import register_search
from navigation import register_navigation
from performance_metrics import scorecard, PERIODS
from zip_metadata import source_info, generated_info
from case_sync import SyncConnection, CaseSync
from references import register_references
import shutil
import os
import sqlite3
import secrets
import functools
import json
import re
import io
import zipfile
import hashlib
import csv
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from flask import make_response, Flask, request, session, redirect, render_template, abort, flash, send_file, g, url_for
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from reporting import is_backup, OUTPUT, current_report
from mip import create_mip, mip_archive_name, CATEGORIES, REPORT_TEMPLATE, GUIDANCE, OPTIONAL_TEMPLATES
from authorization import has_permission, initialize_roles
import case_impact

STAGES = ['Not started', 'Malware Analysis',
          'Packaging & Delivery', 'Completed']
APP_DIR = Path(__file__).resolve().parent
configured_data = Path(os.environ.get('MARE_DATA_DIR') or 'data').expanduser()
ROOT = (configured_data if configured_data.is_absolute()
        else APP_DIR/configured_data).resolve()
ROOT.mkdir(parents=True, exist_ok=True)
from backup_workspace import bootstrap_guard
backup_bootstrap_fd = bootstrap_guard(ROOT)
secret = ROOT/'session.key'
if not secret.exists():
    fd = os.open(secret, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(secrets.token_hex(32))
from base_path import configure_base_path

app = Flask(__name__)
app.config.update(SECRET_KEY=os.environ.get('MARE_SECRET_KEY') or secret.read_text(), MAX_CONTENT_LENGTH=500*1024*1024, SESSION_COOKIE_HTTPONLY=True,
                  MWS_CREDENTIAL_ENCRYPTION_KEY=os.environ.get(MASTER_KEY),
                  MWS_DROPZONE_ALLOW_HTTP=os.environ.get('MWS_DROPZONE_ALLOW_HTTP', '').strip().lower()
                  in {'1', 'true', 'yes', 'on'},
                  MWS_DROPZONE_VERIFY_TLS=os.environ.get('MWS_DROPZONE_VERIFY_TLS', '').strip().lower()
                  not in {'0', 'false', 'no', 'off'},
                  SESSION_COOKIE_SAMESITE='Lax', SESSION_COOKIE_SECURE=os.environ.get('MARE_SECURE_COOKIES') == '1', PERMANENT_SESSION_LIFETIME=28800)


def db():
    if 'db' not in g:
        g.db = sqlite3.connect(ROOT/'workflow.sqlite3', factory=SyncConnection)
        g.db.row_factory = sqlite3.Row
        g.db.execute('PRAGMA foreign_keys=ON')
        g.db.execute('PRAGMA busy_timeout=5000')
    return g.db


@app.teardown_appcontext
def close(_):
    if 'db' in g:
        g.db.close()
    if 'backup_lock_fd' in g:
        os.close(g.backup_lock_fd)


def now(): return datetime.now(timezone.utc).isoformat(timespec='seconds')


def run(sql, args=()):
    c = db().execute(sql, args)
    db().commit()
    return c


with app.app_context():
    db().executescript('''
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE NOT NULL,password TEXT NOT NULL,role TEXT NOT NULL,active INTEGER DEFAULT 1,forced INTEGER DEFAULT 1,version INTEGER DEFAULT 1,last_login TEXT);
    CREATE TABLE IF NOT EXISTS cases(id INTEGER PRIMARY KEY,number TEXT UNIQUE NOT NULL,name TEXT NOT NULL,description TEXT,stage INTEGER DEFAULT 0,created TEXT NOT NULL,owner INTEGER REFERENCES users(id));
    CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY,case_id INTEGER REFERENCES cases(id),body TEXT NOT NULL,author TEXT,created TEXT);
    CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY,case_id INTEGER REFERENCES cases(id),title TEXT NOT NULL,done INTEGER DEFAULT 0,created TEXT);
    CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY,case_id INTEGER REFERENCES cases(id),stage INTEGER,author TEXT,created TEXT);
    CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY,actor TEXT,action TEXT,created TEXT);
    CREATE TABLE IF NOT EXISTS attempts(username TEXT PRIMARY KEY,count INTEGER,window INTEGER);
    CREATE TABLE IF NOT EXISTS site_settings(name TEXT PRIMARY KEY,value TEXT NOT NULL);
    INSERT OR IGNORE INTO site_settings VALUES('sample_archive_password','infected');
    ''')
# Additive migrations preserve existing accounts, cases, and notes.
with app.app_context():
    for table, column, definition in [('tasks', 'body', "TEXT DEFAULT ''"), ('cases', 'external_system', "TEXT DEFAULT ''"), ('cases', 'external_number', "TEXT DEFAULT ''"), ('cases', 'report_path', "TEXT DEFAULT ''"), ('notes', 'title', "TEXT DEFAULT ''"), ('notes', 'include_export', 'INTEGER DEFAULT 0'), ('history', 'outcome', "TEXT DEFAULT 'Done'"), ('history', 'reason', "TEXT DEFAULT ''")]:
        if column not in [r[1] for r in db().execute(f'PRAGMA table_info({table})')]:
            db().execute(
                f'ALTER TABLE {table} ADD COLUMN {column} {definition}')
    db().executescript("""
    CREATE TABLE IF NOT EXISTS case_sequence(id INTEGER PRIMARY KEY CHECK(id=1),value INTEGER NOT NULL);
    INSERT OR IGNORE INTO case_sequence VALUES(1,0);
    CREATE TABLE IF NOT EXISTS reserved_case_numbers(number TEXT PRIMARY KEY);
    INSERT OR IGNORE INTO reserved_case_numbers SELECT number FROM cases;
    CREATE TRIGGER IF NOT EXISTS reserve_case_number AFTER INSERT ON cases BEGIN
      INSERT OR IGNORE INTO reserved_case_numbers VALUES(NEW.number);
    END;
    CREATE TRIGGER IF NOT EXISTS immutable_case_number BEFORE UPDATE OF number ON cases
      WHEN NEW.number != OLD.number BEGIN SELECT RAISE(ABORT,'System case numbers are immutable'); END;
    CREATE TABLE IF NOT EXISTS readiness(case_id INTEGER REFERENCES cases(id),category TEXT,status TEXT DEFAULT 'Pending',reason TEXT DEFAULT '',PRIMARY KEY(case_id,category));
    CREATE TABLE IF NOT EXISTS artifacts(case_id INTEGER REFERENCES cases(id),path TEXT,description TEXT DEFAULT '',usage TEXT DEFAULT '',PRIMARY KEY(case_id,path));
    CREATE TABLE IF NOT EXISTS drafts(case_id INTEGER REFERENCES cases(id),user_id INTEGER REFERENCES users(id),title TEXT,body TEXT,updated TEXT,PRIMARY KEY(case_id,user_id));
    CREATE TABLE IF NOT EXISTS deferred(case_id INTEGER REFERENCES cases(id),stage INTEGER,reason TEXT,resolved INTEGER DEFAULT 0,PRIMARY KEY(case_id,stage));
    """)
    db().commit()


with app.app_context():
    columns = {row[1] for row in db().execute('PRAGMA table_info(tasks)')}
    if 'state' not in columns:
        db().execute("ALTER TABLE tasks ADD COLUMN state TEXT DEFAULT 'Not Started'")
        db().execute("UPDATE tasks SET state=CASE WHEN done=1 THEN 'Completed' ELSE 'Not Started' END")
    if 'priority' not in columns:
        db().execute("ALTER TABLE tasks ADD COLUMN priority TEXT DEFAULT 'Normal'")
    if 'autosave_minutes' not in {row[1] for row in db().execute('PRAGMA table_info(users)')}:
        db().execute('ALTER TABLE users ADD COLUMN autosave_minutes INTEGER NOT NULL DEFAULT 5')
    if 'autosave_enabled' not in {row[1] for row in db().execute('PRAGMA table_info(users)')}:
        db().execute('ALTER TABLE users ADD COLUMN autosave_enabled INTEGER NOT NULL DEFAULT 1')
    if 'board_view' not in {row[1] for row in db().execute('PRAGMA table_info(users)')}:
        db().execute("ALTER TABLE users ADD COLUMN board_view TEXT NOT NULL DEFAULT 'cards'")
    if 'board_sort' not in {row[1] for row in db().execute('PRAGMA table_info(users)')}:
        db().execute("ALTER TABLE users ADD COLUMN board_sort TEXT NOT NULL DEFAULT 'newest'")
    if 'board_sort_direction' not in {row[1] for row in db().execute('PRAGMA table_info(users)')}:
        db().execute("ALTER TABLE users ADD COLUMN board_sort_direction TEXT NOT NULL DEFAULT 'desc'")
    if 'user_uuid' not in {row[1] for row in db().execute('PRAGMA table_info(users)')}:
        db().execute('ALTER TABLE users ADD COLUMN user_uuid TEXT')
    db().execute("UPDATE users SET user_uuid=lower(hex(randomblob(16))) WHERE user_uuid IS NULL")
    db().executescript('''CREATE UNIQUE INDEX IF NOT EXISTS user_uuid_unique ON users(user_uuid);
    CREATE TRIGGER IF NOT EXISTS user_identity_new AFTER INSERT ON users WHEN NEW.user_uuid IS NULL BEGIN
    UPDATE users SET user_uuid=lower(hex(randomblob(16))),autosave_minutes=5 WHERE id=NEW.id;
    END;
    CREATE TRIGGER IF NOT EXISTS user_identity_fixed BEFORE UPDATE OF user_uuid ON users WHEN OLD.user_uuid IS NOT NULL AND NEW.user_uuid IS NOT OLD.user_uuid BEGIN SELECT RAISE(ABORT,'User identifiers are immutable'); END;''')
    case_columns = {row[1] for row in db().execute('PRAGMA table_info(cases)')}
    if 'owner_required' not in case_columns:
        db().execute('ALTER TABLE cases ADD COLUMN owner_required INTEGER NOT NULL DEFAULT 0')
    if 'creator' not in case_columns:
        db().execute('ALTER TABLE cases ADD COLUMN creator INTEGER REFERENCES users(id)')
        db().execute('ALTER TABLE cases ADD COLUMN creator_username TEXT')
        db().execute('UPDATE cases SET creator=owner,creator_username=(SELECT username FROM users WHERE id=cases.owner)')
    db().execute("UPDATE artifacts SET usage=''")
    db().commit()


def migrate_analysis_stages(connection):
    """Merge legacy stages once, preserving history and all deferred reasons."""
    with connection:
        connection.execute(
            'CREATE TABLE IF NOT EXISTS schema_migrations(name TEXT PRIMARY KEY)')
        connection.execute('BEGIN IMMEDIATE')
        if connection.execute("SELECT 1 FROM schema_migrations WHERE name='merged-analysis-stages'").fetchone():
            return
        for table in ('cases', 'history'):
            connection.execute(
                f'UPDATE {table} SET stage=stage-1 WHERE stage>=3')
        rows = connection.execute(
            'SELECT * FROM deferred ORDER BY case_id,stage').fetchall()
        connection.execute('DELETE FROM deferred')
        merged = {}
        for row in rows:
            stage = row['stage']-1 if row['stage'] >= 3 else row['stage']
            key = (row['case_id'], stage)
            if key in merged:
                reason, resolved = merged[key]
                merged[key] = (reason+'\n'+row['reason'],
                               min(resolved, row['resolved']))
            else:
                merged[key] = (row['reason'], row['resolved'])
        for (cid, stage), (reason, resolved) in merged.items():
            connection.execute(
                'INSERT INTO deferred VALUES(?,?,?,?)', (cid, stage, reason, resolved))
        connection.execute(
            "INSERT INTO schema_migrations VALUES('merged-analysis-stages')")


def migrate_five_stages(connection):
    mapping = {0: 0, 1: 1, 2: 1, 3: 1, 4: 2, 5: 3, 6: 4}
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        if connection.execute("SELECT 1 FROM schema_migrations WHERE name='five-stage-workflow'").fetchone():
            return
        for table in ('cases', 'history'):
            connection.execute(
                f'UPDATE {table} SET stage=CASE stage WHEN 0 THEN 0 WHEN 1 THEN 1 WHEN 2 THEN 1 WHEN 3 THEN 1 WHEN 4 THEN 2 WHEN 5 THEN 3 WHEN 6 THEN 4 ELSE stage END')
        rows = connection.execute(
            'SELECT * FROM deferred ORDER BY case_id,stage').fetchall()
        connection.execute('DELETE FROM deferred')
        merged = {}
        for row in rows:
            key = (row['case_id'], mapping[row['stage']])
            reason, resolved = merged.get(key, ('', 1))
            merged[key] = ((reason+'\n' if reason else '') +
                           row['reason'], min(resolved, row['resolved']))
        for (cid, stage), (reason, resolved) in merged.items():
            connection.execute(
                'INSERT INTO deferred VALUES(?,?,?,?)', (cid, stage, reason, resolved))
        connection.execute(
            "INSERT INTO schema_migrations VALUES('five-stage-workflow')")


def migrate_four_stages(connection):
    mapping = {0: 0, 1: 1, 2: 1, 3: 2, 4: 3}
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        if connection.execute("SELECT 1 FROM schema_migrations WHERE name='four-stage-workflow'").fetchone():
            return
        for table in ('cases', 'history'):
            connection.execute(
                f'UPDATE {table} SET stage=CASE stage WHEN 0 THEN 0 WHEN 1 THEN 1 WHEN 2 THEN 1 WHEN 3 THEN 2 WHEN 4 THEN 3 ELSE stage END')
        rows = connection.execute(
            'SELECT * FROM deferred ORDER BY case_id,stage').fetchall()
        connection.execute('DELETE FROM deferred')
        merged = {}
        for row in rows:
            key = (row['case_id'], mapping[row['stage']])
            reason, resolved = merged.get(key, ('', 1))
            merged[key] = ((reason+'\n' if reason else '') +
                           row['reason'], min(resolved, row['resolved']))
        for (cid, stage), (reason, resolved) in merged.items():
            connection.execute(
                'INSERT INTO deferred VALUES(?,?,?,?)', (cid, stage, reason, resolved))
        connection.execute(
            "INSERT INTO schema_migrations VALUES('four-stage-workflow')")


with app.app_context():
    migrate_analysis_stages(db())
    migrate_five_stages(db())
    migrate_four_stages(db())
    case_impact.initialize(db())
    case_tlp.initialize(db())
    case_impact.initialize_assessment(db())
    completion_summary.initialize(db())
    initialize_roles(db())
    if not db().execute("SELECT 1 FROM schema_migrations WHERE name='one-minute-autosave'").fetchone():
        db().execute('UPDATE users SET autosave_minutes=1 WHERE autosave_minutes=5')
        db().execute("INSERT INTO schema_migrations VALUES('one-minute-autosave')")
        db().commit()
    if not db().execute("SELECT 1 FROM schema_migrations WHERE name='five-minute-autosave-default'").fetchone():
        db().execute('UPDATE users SET autosave_minutes=5 WHERE autosave_minutes=1')
        db().execute("INSERT INTO schema_migrations VALUES('five-minute-autosave-default')")
        db().commit()


def ensure_package(cid):
    root = package(cid)
    if not root.exists():
        create_mip(root.parent, 'mip', 'SAFE')
    # Existing assets are retained. New cases use only the simplified layout.
    for folder in CATEGORIES:
        (root/folder).mkdir(exist_ok=True)
    from mip import clean_mapping_placeholders
    clean_mapping_placeholders(root)
    marker = root/'.layout-v2'
    if not marker.exists():
        import shutil
        moves = {'indicators': 'iocs', 'decoders': 'scripts', 'configs': 'supporting/configs', 'network': 'supporting/network',
                 'artifacts': 'supporting/artifacts', 'references': 'supporting/references', 'detections': 'supporting/detections'}
        for old, new in moves.items():
            source = root/old
            if not source.exists():
                continue
            for original in source.rglob('*'):
                if original.is_file() and not original.is_symlink():
                    target = root/new/original.relative_to(source)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if not target.exists():
                        shutil.copy2(original, target)
        marker.write_text(
            'Simplified deliverable layout; original legacy folders retained.\n')
    return root


def package_files(cid):
    root = ensure_package(cid)
    return [{'path': p.relative_to(root).as_posix(), 'dir': p.is_dir(), 'size': p.stat().st_size if p.is_file() else 0} for p in sorted(root.rglob('*')) if not p.is_symlink() and not is_backup(p.relative_to(root))]


def raw_package_file(rel, include_samples=False):
    from standard_package import raw_file
    return raw_file(rel, include_samples)


def deliverable_file(cid, rel):
    from standard_package import standard_file
    return standard_file(case(cid), package(cid), rel)


def readiness(cid):
    from package_status import states
    return states(db(), case(cid), ensure_package(cid))


def completion_items(cid):
    root = ensure_package(cid)
    c = case(cid)
    items = []
    for r in readiness(cid):
        if r['status'] == 'Empty':
            items.append({'message': r['label']+': Empty. Add saved content or mark the section Not applicable.',
                         'action': 'Open '+r['label'], 'target': 'readiness-'+r['category'], 'tab': 'package'})
    from indicator_types import inspect_sections
    from indicators import load_table as indicator_table
    indicator_issues=inspect_sections(indicator_table(db,cid)['sections'])['issues']
    if indicator_issues:
        items.append({'message':f'Indicator STIX unavailable: {len(indicator_issues)} rows need correction or a supported export mapping.',
                      'action':'Correct indicators','target':'indicator-workspace','tab':'indicators'})
    report = root/'reports/malware-analysis-report.md'
    word = root/current_report(c, root)
    if not (word.is_file() and word.stat().st_size > 0) and (not report.exists() or not report.read_text(errors='replace').strip() or report.read_text(errors='replace').strip() == REPORT_TEMPLATE.strip()):
        items.append({'message': 'A completed analysis report is missing. Complete the Markdown report or generate/upload the Word report.',
                     'action': 'Open Report', 'target': 'panel-report', 'tab': 'report'})
    for t in db().execute('SELECT title FROM tasks WHERE case_id=? AND done=0', (cid,)):
        items.append({'message': 'Open task: '+t['title']+'. Guidance only; task completion does not block the Case.', 'advisory':True,
                     'action': 'Open Tasks', 'target': 'case-tasks', 'tab': 'tasks'})
    for d in db().execute('SELECT stage FROM deferred WHERE case_id=? AND resolved=0', (cid,)):
        items.append({'message': 'Deferred work remains for ' +
                     STAGES[d['stage']]+'. Resolve it in the stage history.', 'action': 'Open deferred work', 'target': 'stage-history', 'tab': 'workbench'})
    if db().execute("SELECT 1 FROM report_jobs WHERE case_id=? AND status IN ('queued','running')", (cid,)).fetchone():
        items.append({'message': 'Wait for report generation to finish.',
                     'action': 'Open report progress', 'target': 'panel-report', 'tab': 'report'})
    return items


def review_issues(cid): return [item['message']
                                for item in completion_items(cid) if not item.get('advisory')]


def audit(action): run('INSERT INTO audit(actor,action,created) VALUES(?,?,?)',
                       (g.user['username'] if g.user else 'system', action, now()))


API_HITS = {}


@app.before_request
def protect():
    if request.method == 'POST' and os.name == 'posix':
        import fcntl
        fd = os.open(ROOT/'.backup.lock', os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if request.endpoint in (
                'database_backup', 'api.api_database_backup') else fcntl.LOCK_SH)
        except Exception:
            os.close(fd)
            raise
        g.backup_lock_fd = fd
    if request.endpoint in ('backup_import', 'api.api_import_backup', 'backup_jobs_create') or (request.path.startswith('/api/v1/backup-jobs') and request.method == 'POST'):
        request.max_content_length = 1024*1024*1024
    g.user = None
    if request.path.startswith('/api/v1/'):
        authorization = request.headers.get('Authorization', '')
        scheme, separator, token = authorization.partition(' ')
        if not separator or scheme.lower() != 'bearer' or not token:
            return {'error': 'A bearer token is required.'}, 401, {'WWW-Authenticate': 'Bearer'}
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        user = db().execute('SELECT api_tokens.id AS api_token_id,users.* FROM api_tokens JOIN users ON users.id=api_tokens.user_id WHERE api_tokens.token_hash=? AND api_tokens.revoked IS NULL AND (api_tokens.expires IS NULL OR api_tokens.expires>?)', (token_hash, now())).fetchone()
        if not user or not user['active']:
            return {'error': 'Invalid, expired, or revoked bearer token.'}, 401, {'WWW-Authenticate': 'Bearer'}
        if user['forced']:
            return {'error': 'Change the temporary password in the web account before using the API.'}, 403
        g.user = user
        g.api_token_id = user['api_token_id']
        import time
        limit = int(os.environ.get('MARE_API_RATE_LIMIT', '600'))
        minute = int(time.time()//60)
        window, count = API_HITS.get(g.api_token_id, (minute, 0))
        count = count+1 if window == minute else 1
        API_HITS[g.api_token_id] = (minute, count)
        if limit > 0 and count > limit:
            return {'error': 'Rate limit exceeded.'}, 429, {'Retry-After': '60'}
        run('UPDATE api_tokens SET last_used=? WHERE id=?', (now(), g.api_token_id))
        return
    if session.get('uid'):
        u = db().execute('SELECT * FROM users WHERE id=?',
                         (session['uid'],)).fetchone()
        if u and u['active'] and u['version'] == session.get('version'):
            g.user = u
        else:
            session.clear()
    if request.endpoint == 'static':
        return
    if request.endpoint in ('save_vt_feature', 'save_vt_credential', 'test_vt_connection',
                            'save_dropzone_settings', 'test_dropzone_connection', 'dropzone_submit', 'dropzone_poll'):
        request.max_content_length = 8192
    elif request.endpoint == 'yara_jobs':
        request.max_content_length = app.config['YARA_UPLOAD_LIMIT']*2+300000
    elif request.endpoint in ('yara_save','yara_draft','yara_download'):
        request.max_content_length = 600000
    elif request.endpoint == 'snort_jobs':
        request.max_content_length = app.config['SNORT_UPLOAD_LIMIT']*2+300000
    elif request.endpoint in ('snort_save','snort_normalize','snort_draft','snort_download'):
        request.max_content_length = 600000
    if request.method == 'POST' and (not session.get('csrf') or not secrets.compare_digest(session['csrf'], request.form.get('csrf', ''))):
        abort(403)
    if request.endpoint not in ('login', 'static', 'dashboards_directory', 'cases_dashboard', 'cases_dashboard_data', 'family_dashboard', 'family_dashboard_data', 'actor_dashboard', 'actor_dashboard_data'):
        if not g.user:
            from dashboard_directory import safe_dashboard_return
            destination = safe_dashboard_return(app_url(request.path, internal=True))
            return redirect(app_url(url_for('login', next=destination) if destination else url_for('login')))
        if g.user['forced'] and request.endpoint not in ('account', 'logout'):
            return redirect(app_url(url_for('account')))


@app.before_request
def enforce_case_stage():
    if request.path.startswith('/api/v1/'):
        return
    cid = (request.view_args or {}).get('cid')
    if cid is None or request.method != 'POST' or not g.user:
        return
    c = case(cid)
    message = None
    # Copying definitions to the global library does not mutate the source Case.
    if request.endpoint == 'detail' and request.form.get('operation') == 'impact':
        return
    if request.endpoint in ('assign_case_owner', 'package_bulk_download', 'backup_single_export', 'delete_case', 'markdown_preview', 'case_notebook_preview', 'web_task_collection_from_tasks', 'dropzone_poll'):
        return
    if c['owner_required'] and not c['owner_active'] and request.endpoint != 'detail' and not (request.endpoint == 'progress' and c['stage'] == 0):
        return {'error': 'Assign an active owner in Case details to resume this case at its current stage.'}, 409
    if request.endpoint == 'archive':
        if c['stage'] not in (2, 3):
            message = 'MIP ZIP generation is available during Packaging & Delivery or Completed.'
    elif request.endpoint not in ('progress', 'reopen_case', 'delete_case'):
        if c['stage'] == 0 and request.endpoint != 'detail':
            message = 'Start analysis before adding or editing case content.'
        elif c['stage'] == 3:
            message = 'Reopen this case before editing its content.'
    if message:
        return {'error': message}, 409


@app.context_processor
def context():
    session.setdefault('csrf', secrets.token_urlsafe(32))
    return dict(tlp_metadata=case_tlp.METADATA, default_case_tlp=case_tlp.default(db()), user=g.user, csrf=session['csrf'], stages=STAGES, impact_types=case_impact.TYPES, categories=CATEGORIES, guidance=GUIDANCE, active_users=db().execute("SELECT id,username FROM users WHERE active=1 ORDER BY username").fetchall())


def admin(f):
    @functools.wraps(f)
    def wrapped(*a, **kw):
        if not g.user or g.user['role'] != 'Administrator':
            abort(403)
        return f(*a, **kw)
    return wrapped





def assigned_owner(form, current=None):
    value = form.get('owner_id', str(current or '')).strip()
    if not value:
        return None
    if not value.isdigit() or not db().execute('SELECT 1 FROM users WHERE id=? AND active=1', (value,)).fetchone():
        abort(400)
    return int(value)


def case(cid):
    c = db().execute(CASE_QUERY+' WHERE c.id=?', (cid,)).fetchone()
    if not c:
        abort(404)
    return c


def package(cid): return ROOT/'cases'/str(cid)/'mip'


def sample_archive_password():
    row = db().execute(
        "SELECT value FROM site_settings WHERE name='sample_archive_password'").fetchone()
    return row['value'] if row else 'infected'


def safe_path(cid, rel):
    if is_backup(rel):
        abort(404)
    root = package(cid).resolve()
    p = (root/rel).resolve()
    if p == root or root not in p.parents or any(x.is_symlink() for x in [p, *p.parents]):
        abort(400)
    return p


@app.route('/login', methods=['GET', 'POST'])
def login():
    from dashboard_directory import safe_dashboard_return
    next_url = safe_dashboard_return(request.form.get('next') if request.method == 'POST' else request.args.get('next'))
    if request.method == 'POST':
        import time
        username = request.form.get('username', '').strip()
        stamp = int(time.time())
        a = db().execute('SELECT * FROM attempts WHERE username=?', (username,)).fetchone()
        if a and stamp-a['window'] < 900 and a['count'] >= 10:
            abort(429)
        u = db().execute('SELECT * FROM users WHERE username=?', (username,)).fetchone()
        if u and u['active'] and check_password_hash(u['password'], request.form.get('password', '')):
            session.clear()
            session.update(uid=u['id'], version=u['version'],
                           csrf=secrets.token_urlsafe(32))
            session.permanent = True
            run('DELETE FROM attempts WHERE username=?', (username,))
            run('UPDATE users SET last_login=? WHERE id=?', (now(), u['id']))
            return redirect(app_url(url_for('account') if u['forced'] else (next_url or url_for('dashboard'))))
        count = a['count']+1 if a and stamp-a['window'] < 900 else 1
        run('INSERT OR REPLACE INTO attempts VALUES(?,?,?)',
            (username, count, a['window'] if count > 1 else stamp))
        flash('Invalid username or password.')
    return render_template('login.html', next_url=next_url)


@app.post('/logout')
def logout(): session.clear(); return redirect(app_url('/login', internal=True))


@app.route('/account', methods=['GET', 'POST'])
@app.route('/settings/general', methods=['GET', 'POST'])
def account():
    if request.method == 'GET' and request.path == '/account':
        return legacy_redirect('account')
    if request.method == 'POST':
        p = request.form.get('password', '')
        if not check_password_hash(g.user['password'], request.form.get('current', '')):
            flash('Current password is incorrect.')
        elif len(p) < 12 or p != request.form.get('confirm'):
            flash('Use at least 12 characters and matching passwords.')
        else:
            run('UPDATE users SET password=?,forced=0,version=version+1 WHERE id=?',
                (generate_password_hash(p), g.user['id']))
            session['version'] += 1
            audit('Changed own password')
            flash('Password changed.')
            return redirect(app_url(saved_destination(app_url('/', internal=True))))
    password = sample_archive_password(
    ) if g.user['role'] == 'Administrator' else None
    return render_template('account.html', sample_archive_password=password,
                           completion_folders=completion_summary.folders(db()) if password is not None else {},
                           completion_destinations=completion_summary.DESTINATIONS)


@app.post('/settings/completion-destinations')
@admin
def save_completion_destinations():
    try:
        values = [(name, completion_summary.normalize_destination(request.form.get(name, '')))
                  for name, _ in completion_summary.DESTINATIONS.values()]
    except ValueError as error:
        flash(str(error))
    else:
        db().executemany(
            'INSERT INTO site_settings(name,value) VALUES(?,?) '
            'ON CONFLICT(name) DO UPDATE SET value=excluded.value', values)
        audit('Updated Case completion summary destinations')
        flash('Completion summary destinations saved.')
    return redirect(url_for('account') + '#completion-destinations')


@app.post('/settings/default-case-tlp')
@admin
def save_default_case_tlp():
    try: value = case_tlp.validate(request.form.get('tlp'))
    except ValueError as error: return {'error':str(error)}, 400
    run("INSERT INTO site_settings(name,value) VALUES('default_case_tlp',?) ON CONFLICT(name) DO UPDATE SET value=excluded.value", (value,))
    audit('Changed Default Case TLP to '+value)
    flash('Default Case TLP saved. Existing cases keep their saved TLP.')
    return redirect(app_url(saved_destination(url_for('account'))))


@app.route('/account/autosave', methods=['GET', 'POST'])
def save_autosave_settings():
    if request.method == 'GET':
        response = app.json.response(user_uuid=g.user['user_uuid'], enabled=bool(g.user['autosave_enabled']))
        response.headers['Cache-Control'] = 'no-store'
        return response
    raw = request.form.get('autosave_minutes', '').strip()
    try:
        minutes = int(raw)
        if minutes < 1 or minutes > 9223372036854775807:
            raise ValueError()
    except ValueError:
        flash('Enter a positive whole number of minutes.')
        return redirect(app_url(url_for('account')))
    enabled = request.form.getlist('autosave_enabled')
    if enabled:
        if enabled[-1] not in ('0', '1'):
            abort(400)
        run('UPDATE users SET autosave_enabled=? WHERE id=?', (int(enabled[-1]), g.user['id']))
    run('UPDATE users SET autosave_minutes=? WHERE id=?',
        (minutes, g.user['id']))
    flash('Autosave settings saved. The interval applies when case pages are opened or refreshed.')
    return redirect(app_url(saved_destination(url_for('account'))))


@app.post('/account/board-view')
def save_board_view():
    view = request.form.get('board_view')
    if view not in ('cards', 'table'):
        flash('Choose a valid board view.')
        return redirect(app_url(url_for('account')))
    run('UPDATE users SET board_view=? WHERE id=?', (view, g.user['id']))
    flash('Default board view saved.')
    return redirect(app_url(saved_destination(url_for('account'))))


@app.post('/account/sample-password')
@admin
def save_sample_archive_password():
    password = request.form.get('sample_archive_password', '')
    if not password or len(password) > 256 or '\x00' in password:
        flash('Enter a sample archive password of 1–256 characters.')
        return redirect(app_url(url_for('account')))
    run("INSERT INTO site_settings(name,value) VALUES('sample_archive_password',?) ON CONFLICT(name) DO UPDATE SET value=excluded.value", (password,))
    audit('Changed the sample archive password')
    flash('Sample archive password saved. It applies to future uploads only.')
    return redirect(app_url(saved_destination(url_for('account'))))


BOARD_SORT_COLUMNS = ('number', 'title', 'impact', 'owner', 'creator', 'stage', 'reviewed')


@app.post('/account/board-sort')
def save_board_sort():
    column = request.form.get('column')
    direction = request.form.get('direction')
    if column not in BOARD_SORT_COLUMNS or direction not in ('asc', 'desc'):
        abort(400)
    run('UPDATE users SET board_sort=?,board_sort_direction=? WHERE id=?',
        (column, direction, g.user['id']))
    return redirect(app_url(url_for('dashboard', view='table', q=request.form.get('q', ''),
                            match=request.form.get('match', 'any'), tag=request.form.getlist('tag'),
                            stage=request.form.getlist('stage'), impact=request.form.get('impact') if request.form.get('impact') in ('yes','no') else None)))


@app.get('/')
def dashboard():
    stage_values = request.args.getlist('stage')
    if len(stage_values) > len(STAGES) or any(value not in ('0', '1', '2', '3') for value in stage_values):
        abort(400)
    selected_stages = sorted(set(map(int, stage_values)))
    selected = request.args.getlist('tag')
    if len(selected) > 100 or any(not v.isdigit() or len(v) > 10 for v in selected): abort(400)
    selected = sorted(set(map(int, selected)))
    match = request.args.get('match', 'any')
    if match not in ('any', 'all'): abort(400)
    can_read_tags = has_permission(g.user, 'tags:read', db())
    if selected and not can_read_tags: abort(403)
    if selected and tag_prototype(db()): abort(503, 'Prototype tag migration required.')
    impact_filter = request.args.get('impact', 'all')
    if impact_filter not in ('all','yes','no'): abort(400)
    query = request.args.get('q', '').strip()
    sql, args = case_filter(selected, match)
    cases = [dict(c) for c in db().execute(CASE_QUERY+" WHERE "+CASE_ELIGIBILITY+" AND (instr(lower(c.name),?)>0 OR instr(lower(c.number),?)>0 OR instr(lower(coalesce(c.description,'')),?)>0)"+sql+' ORDER BY c.id DESC', [query.lower()]*3+args)]
    if impact_filter != 'all':
        cases = [c for c in cases if bool(c['impact_confirmed']) == (impact_filter == 'yes')]
    stage_counts = {stage: sum(c['stage'] == stage for c in cases) for stage in range(len(STAGES))}
    metrics = [
        {'label': 'All MIPs', 'count': inventory_total(db()),
         'url': url_for('dashboard', view=request.args.get('view') if request.args.get('view') in ('cards', 'table') else g.user['board_view']),
         'active': not selected_stages and not selected and not query and impact_filter == 'all'},
    ]
    for label, values in [('Not started', [0]), ('In progress', [1, 2]), ('Completed', [3])]:
        metrics.append({'label': label, 'count': sum(stage_counts[value] for value in values),
                        'url': url_for('dashboard', view=request.args.get('view') if request.args.get('view') in ('cards', 'table') else g.user['board_view'], q=query, match=match, tag=selected, stage=values, impact=impact_filter if impact_filter!='all' else None),
                        'active': selected_stages == values})
    if selected_stages:
        cases = [c for c in cases if c['stage'] in selected_stages]
    tag_map = {}
    if can_read_tags and not tag_prototype(db()):
        for tag in tag_assignments(db()): tag_map.setdefault(tag['case_id'], []).append(tag)
    for c in cases:
        c['readiness'] = readiness(c['id'])
    board_sort = g.user['board_sort']
    sort_direction = g.user['board_sort_direction']
    if board_sort not in BOARD_SORT_COLUMNS:
        board_sort, sort_direction = 'newest', 'desc'
    if sort_direction not in ('asc', 'desc'):
        sort_direction = 'asc'
    sort_keys = {
        'newest': lambda c: c['id'],
        'number': lambda c: c['number'].casefold(),
        'title': lambda c: c['name'].casefold(),
        'impact': lambda c: bool(c.get('impact_confirmed')),
        'owner': lambda c: (c['owner_name'] or 'Unassigned').casefold(),
        'creator': lambda c: c['creator_name'].casefold(),
        'stage': lambda c: c['stage'],
        'reviewed': lambda c: sum(r['status'] not in ('Empty','Pending') for r in c['readiness']) / (len(c['readiness']) or 1),
    }
    if board_sort == 'impact':
        # Stable boolean groups retain the existing newest-first order on ties.
        cases.sort(key=sort_keys['impact'], reverse=sort_direction == 'desc')
    else:
        cases.sort(key=lambda c: (sort_keys[board_sort](c), c['id']), reverse=sort_direction == 'desc')
    view = request.args.get('view')
    if view not in ('cards', 'table'):
        view = g.user['board_view']
    selected_labels = {t['id']: t['name'] for rows in tag_map.values() for t in rows if t['id'] in selected}
    if selected and not tag_prototype(db()):
        selected_labels.update({r['id']:r['name'] for r in db().execute('SELECT id,name FROM tags WHERE id IN ('+','.join('?' for _ in selected)+')', selected)})
    return render_template('dashboard.html', impact_filter=impact_filter, board_metrics=metrics, selected_stages=selected_stages, board_sort=board_sort, sort_direction=sort_direction, selected_tag_labels=selected_labels, cases=cases, view=view, board_query=query, selected_tags=selected, tag_match=match, board_tags=tag_map)


def metrics_data():
    from collections import Counter
    connection=db();connection.execute('SAVEPOINT api_metrics')
    try:
        cases=inventory(connection)
        users=[dict(row) for row in connection.execute('SELECT id,username,active FROM users ORDER BY username')]
    finally:connection.execute('RELEASE api_metrics')
    creators=Counter(c['creator'] for c in cases)
    owners=Counter(c['owner'] for c in cases)
    progress=Counter(c['owner'] for c in cases if c['stage'] in (1,2))
    completed=Counter(c['owner'] for c in cases if c['stage']==3)
    for user in users:
        user.update(created_count=creators[user['id']],assigned_count=owners[user['id']],progress_count=progress[user['id']],completed_count=completed[user['id']])
    stage_counts=Counter(c['stage'] for c in cases)
    labels={user['id']:user['username'] for user in users}
    completed_chart=[{'label':labels.get(owner,'Unassigned' if owner is None else f'Deleted owner #{owner}'),'value':count}
                     for owner,count in completed.items()]
    chart_data={'completed':sorted(completed_chart,key=lambda item:item['label']),
                'stages':[{'label':label,'value':sum(stage_counts.get(stage,0) for stage in values)}
                          for label,values in [('Not started',(0,)),('In progress',(1,2)),('Completed',(3,))]]}
    return users, chart_data


@app.get('/metrics')
def metrics():
    if not has_permission(g.user, 'metrics:read', db()):
        abort(403)
    period = request.args.get('weeks', 'all')
    if period not in {"all", *(str(value) for value in PERIODS)}:
        abort(400)
    performance = scorecard(db(), "all" if period == "all" else int(period), timezone_name=app.config.get('DISPLAY_TIMEZONE','UTC'))
    query = request.args.get('impact_q','').strip().casefold()
    rows = [row for row in performance['impact']['rows'] if query in ' '.join(str(row.get(key) or '') for key in ('number','name','owner_name','impact_summary','impact_type')).casefold() or query in case_impact.TYPES.get(row['impact_type'],'').casefold()]
    sort = request.args.get('impact_sort','date')
    columns = {'number':'number','name':'name','owner':'owner_name','type':'impact_type','stage':'stage'}
    if sort not in ('date', *columns): abort(400)
    if sort in columns: rows.sort(key=lambda row: (str(row[columns[sort]] or '').casefold(),row['id']))
    response=make_response(render_template('metrics.html', performance=performance, impact_rows=rows))
    response.headers['Cache-Control']='private, no-store'
    return response


def external_reference(form):
    system = form.get('external_system', '').strip()
    number = form.get('external_number', '').strip()
    if system not in ('', 'Vortex', 'XSIAM', 'JIRA') or len(number) > 200:
        return None
    if bool(system) != bool(number):
        return None
    return system, number


@app.get('/cases/new')
def create_case_page(): return render_template('create_case.html', values={
    'name': datetime.now().strftime('%Y%m%d')+': ', 'tlp':case_tlp.default(db())})


def allocate_case_number(connection):
    sequence = connection.execute(
        'SELECT value FROM case_sequence WHERE id=1').fetchone()[0]
    while True:
        sequence += 1
        number = f'MARE-{datetime.now(timezone.utc).year}-{sequence:06d}'
        if not connection.execute('SELECT 1 FROM reserved_case_numbers WHERE number=?', (number,)).fetchone():
            break
    connection.execute(
        'UPDATE case_sequence SET value=? WHERE id=1', (sequence,))
    return number


@app.post('/cases')
def new_case():
    try: tlp = case_tlp.validate(request.form['tlp']) if 'tlp' in request.form else case_tlp.default(db())
    except ValueError as error:
        flash(str(error))
        return render_template('create_case.html', values=request.form), 400
    title = request.form.get('name', '')
    reference = external_reference(request.form)
    if not title.strip() or len(title) > 200 or reference is None:
        flash('Enter a case name. For an external reference, provide both its system and number.')
        return render_template('create_case.html', values=request.form), 400
    system, external = reference
    owner = assigned_owner(request.form)
    connection = db()
    connection.execute('BEGIN IMMEDIATE')
    try:
        number = allocate_case_number(connection)
        cid = connection.execute('INSERT INTO cases(number,name,description,created,owner,external_system,external_number,creator,creator_username,owner_required,tlp) VALUES(?,?,?,?,?,?,?,?,?,1,?)',
                                 (number, title, request.form.get('description', ''), now(), owner, system, external, g.user['id'], g.user['username'], tlp)).lastrowid
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    ensure_package(cid)
    audit('Created case '+number)
    return redirect(app_url(f'/cases/{cid}', internal=True))


@app.post('/cases/<int:cid>/owner')
def assign_case_owner(cid):
    c = case(cid)
    owner = assigned_owner(request.form)
    run('UPDATE cases SET owner=? WHERE id=?', (owner, cid))
    audit('Updated case owner '+c['number'])
    return redirect(app_url(f'/cases/{cid}?tab=workbench#case-details', internal=True))


@app.route('/cases/<int:cid>', methods=['GET', 'POST'])
def detail(cid):
    c = case(cid)
    if request.method == 'POST':
        if request.form.get('operation') == 'impact':
            if not has_permission(g.user, 'cases:update', db()): abort(403)
            incoming = {'impact_confirmed': request.form.get('impact_confirmed') == '1',
                        'impact_no_known': request.form.get('impact_no_known') == '1'}
            if incoming['impact_confirmed']:
                incoming.update(impact_type=request.form.get('impact_type'), impact_summary=request.form.get('impact_summary', ''))
            try:
                value = case_impact.patch(c, incoming, now())
            except ValueError as error:
                return {'error': str(error)}, 400
            case_impact.write(db(), cid, value)
            db().commit()
            audit('Updated Case Impact '+c['number'])
            if request.form.get('ajax') == '1': return {'saved': True, **value}
            return redirect(url_for('detail', cid=cid, tab='workbench')+'#case-impact')
        if not has_permission(g.user, 'cases:update', db()): abort(403)
        try: tlp = case_tlp.validate(request.form['tlp']) if 'tlp' in request.form else c['tlp']
        except ValueError as error: return {'error':str(error)}, 400
        title = request.form.get('name', '').strip()
        reference = external_reference(request.form)
        if not title or len(title) > 200 or reference is None:
            flash('Enter a case name and a complete optional external reference.')
            return redirect(app_url(request.path, internal=True))
        system, external = reference
        run('UPDATE cases SET name=?,description=?,external_system=?,external_number=?,owner=?,tlp=coalesce(?,tlp) WHERE id=?', (title,
            request.form.get('description', ''), system, external, assigned_owner(request.form, c['owner']), tlp if 'tlp' in request.form else None, cid))
        audit('Updated case details '+c['number']+(f"; TLP {c['tlp']} → {tlp}" if c['tlp'] != tlp else ''))
        return redirect(app_url(request.path, internal=True))
    draft = db().execute('SELECT * FROM drafts WHERE case_id=? AND user_id=?',
                         (cid, g.user['id'])).fetchone()
    root = package(cid)
    files = package_files(cid)
    report_path = current_report(c, root)
    export_files = [f for f in files if not f['dir']
                    and deliverable_file(cid, f['path'])]
    sample_archive_paths = [f['path'] for f in files if not f['dir'] and f['path'].startswith(
        'samples/') and f['path'].lower().endswith('.zip')]
    package_view_files = list(export_files)
    package_view_files.extend(f for f in files if not f['dir'] and f['path'].startswith(
        'samples/') and all(existing['path'] != f['path'] for existing in package_view_files))
    tracked_word = next(
        (f for f in files if f['path'] == report_path and not f['dir']), None)
    if tracked_word and all(f['path'] != report_path for f in package_view_files):
        package_view_files.append(tracked_word)
    report_output_paths = [report_path, Path(
        report_path).with_suffix('.pdf').as_posix()]
    can_update_case = has_permission(g.user, 'cases:update', db())
    completion_preview = None
    if c['stage'] == len(STAGES) - 1 and has_permission(g.user, 'cases:read', db()):
        try:
            completion_preview = completion_summary.summary(db(), c, root, lambda: case_sync.snapshot(cid))
        except Exception:
            app.logger.exception('Could not load completion summary for Case %s', cid)
            completion_preview = {'unavailable': True}
    return render_template('case.html', completion_preview=completion_preview, can_edit_notes=can_update_case, can_edit_indicators=can_update_case, vt_assessment_enabled=feature_enabled(db(), g.user['id']), dropzone_enabled=feature_enabled(db(), g.user['id'], DROPZONE), manual_sections=report_helpers['manual'](cid), word_report_exists=(root/report_path).exists(), word_report_path=report_path, report_output_paths=report_output_paths, package_view_files=package_view_files, sample_archive_paths=sample_archive_paths, c=c, files=files, ready=readiness(cid), export_files=export_files, raw_files=[f for f in files if not f['dir'] and raw_package_file(f['path'])], issues=review_issues(cid), completion=completion_items(cid), draft=draft, notes=db().execute('SELECT * FROM notes WHERE case_id=? ORDER BY id DESC', (cid,)).fetchall(), tasks=db().execute('SELECT * FROM tasks WHERE case_id=? ORDER BY id', (cid,)).fetchall(), history=db().execute('SELECT * FROM history WHERE case_id=? ORDER BY id DESC', (cid,)).fetchall(), artifacts={r['path']: r for r in db().execute('SELECT * FROM artifacts WHERE case_id=?', (cid,))}, deferred=db().execute('SELECT * FROM deferred WHERE case_id=? AND resolved=0', (cid,)).fetchall())


@app.post('/cases/<int:cid>/delete')
def delete_case(cid):
    c = case(cid)
    if request.form.get('confirm_number', '').strip() != c['number']:
        flash('Enter the exact system case number to confirm deletion.')
        return redirect(app_url(f'/cases/{cid}#destructive-commands', internal=True))
    connection = db()
    connection.execute('BEGIN IMMEDIATE')
    folder = ROOT/'cases'/str(cid)
    staged = ROOT/'cases'/('.deleting-'+secrets.token_hex(16))
    moved = False
    try:
        if connection.execute("SELECT 1 FROM report_jobs WHERE case_id=? AND status IN ('queued','running')", (cid,)).fetchone():
            connection.rollback()
            flash('Wait for report generation to finish before deleting this case.')
            return redirect(app_url(f'/cases/{cid}#destructive-commands', internal=True))
        if folder.exists():
            folder.rename(staged)
            moved = True
        for table in ('notes', 'tasks', 'history', 'readiness', 'artifacts', 'drafts', 'deferred', 'report_jobs', 'report_images', 'figure_sequence', 'indicator_tables', 'indicator_sections', 'indicator_table_legacy', 'reference_tables','task_groups','task_collection_applications'):
            connection.execute(f'DELETE FROM {table} WHERE case_id=?', (cid,))
        connection.execute('DELETE FROM cases WHERE id=?', (cid,))
        connection.execute('INSERT INTO audit(actor,action,created) VALUES(?,?,?)',
                           (g.user['username'], 'Deleted case '+c['number'], now()))
        connection.commit()
    except Exception:
        connection.rollback()
        if moved:
            staged.rename(folder)
        raise
    if moved:
        shutil.rmtree(staged)
    flash('Case '+c['number'] +
          ' deleted. Its system case number remains reserved.')
    return redirect(app_url('/', internal=True))


@app.post('/cases/<int:cid>/stage')
def progress(cid):
    c = case(cid)
    try:
        expected = int(request.form['expected'])
    except (KeyError, ValueError):
        abort(400)
    outcome = request.form.get('outcome', 'Done')
    reason = request.form.get('reason', '').strip()
    if outcome not in ('Done', 'No applicable work', 'Deferred'):
        abort(400)
    if outcome != 'Done' and not reason:
        flash('Add a short reason for skipped or deferred work.')
        return redirect(app_url(f'/cases/{cid}', internal=True))
    if c['stage'] != expected:
        flash('Stage changed. Refresh and retry.')
        return redirect(app_url(f'/cases/{cid}', internal=True))
    if expected == 0 and (not c['owner'] or not c['owner_active']):
        flash('Assign an active owner in Case details before starting analysis.')
        return redirect(app_url(f'/cases/{cid}#case-details', internal=True))
    if expected == 0:
        outcome = 'Started'
        reason = ''
    if expected == len(STAGES)-2:
        blockers = review_issues(cid)
        if blockers:
            flash(
                f'Completion blocked: {len(blockers)} outstanding actions. See the completion checklist below.')
            audit(f'Case {cid}: completion blocked — ' + '; '.join(blockers))
            return redirect(app_url(f'/cases/{cid}?tab=review#completion-review', internal=True))
    if 0 <= expected < len(STAGES)-1:
        connection = db()
        cursor = connection.execute(
            'UPDATE cases SET stage=stage+1 WHERE id=? AND stage=?', (cid, expected))
        if cursor.rowcount:
            connection.execute('INSERT INTO history(case_id,stage,author,created,outcome,reason) VALUES(?,?,?,?,?,?)',
                               (cid, expected, g.user['username'], now(), outcome, reason))
            if outcome == 'Deferred':
                connection.execute(
                    'INSERT OR REPLACE INTO deferred VALUES(?,?,?,0)', (cid, expected, reason))
        connection.commit()
        audit(f'Case {cid}: {outcome} — {STAGES[expected]}')
    return redirect(app_url(f'/cases/{cid}', internal=True))


@app.post('/cases/<int:cid>/reopen')
def reopen_case(cid):
    c = case(cid)
    if c['stage'] != 3:
        return {'error': 'Only completed cases can be reopened.'}, 409
    with db():
        db().execute('UPDATE cases SET stage=1 WHERE id=? AND stage=3', (cid,))
        db().execute('INSERT INTO history(case_id,stage,author,created,outcome,reason) VALUES(?,?,?,?,?,?)',
                     (cid, 3, g.user['username'], now(), 'Reopened', 'Returned to Malware Analysis'))
    audit(f'Reopened case {cid}')
    return redirect(app_url(f'/cases/{cid}', internal=True))


@app.post('/cases/<int:cid>/deferred/<int:stage>')
def resolve_deferred(cid, stage):
    case(cid)
    run('UPDATE deferred SET resolved=1 WHERE case_id=? AND stage=?', (cid, stage))
    return redirect(app_url(f'/cases/{cid}', internal=True))


@app.post('/cases/<int:cid>/readiness')
def set_readiness(cid):
    c = case(cid)
    if not has_permission(g.user, 'cases:update', db()): abort(403)
    from package_status import applicability
    try:
        changed=applicability(db(),c,ensure_package(cid),request.form.get('category'),request.form.get('status'),request.form.get('reason',''))
    except FileExistsError as error: return {'error':str(error)},409
    except ValueError as error: return {'error':str(error)},400
    if changed:audit('Updated package applicability '+c['number'])
    if request.form.get('ajax')=='1':return {'readiness':readiness(cid)}
    return redirect(app_url(f'/cases/{cid}?tab=package', internal=True))


@app.post('/cases/<int:cid>/draft')
def save_draft(cid):
    case(cid)
    title = request.form.get('title', '')
    body = request.form.get('body', '')
    run('INSERT OR REPLACE INTO drafts VALUES(?,?,?,?,?)',
        (cid, g.user['id'], title, body, now()))
    return {'saved': True, 'updated': now()}


@app.post('/cases/<int:cid>/notes')
def notes(cid):
    from case_notes import mutate
    mutate(db(),g.user,cid,dict(body=request.form.get('body',''),title=request.form.get('title',''),include_export=request.form.get('include_export')=='1'))
    return redirect(app_url(f'/cases/{cid}?tab=notes', internal=True))


@app.post('/cases/<int:cid>/notes/<int:nid>')
def edit_note(cid, nid):
    from case_notes import mutate
    mutate(db(),g.user,cid,dict(body=request.form.get('body',''),title=request.form.get('title',''),include_export=request.form.get('include_export')=='1'),nid)
    return redirect(app_url(f'/cases/{cid}?tab=notes', internal=True))


def task_fields():
    name = request.form.get('name', request.form.get('title', '')).strip()
    description = request.form.get('description', request.form.get('body', ''))
    priority = request.form.get('priority', 'Normal')
    state = request.form.get('state', 'Not Started')
    if not name or len(name) > 200 or len(description) > 20000 or priority not in ('Low', 'Normal', 'High', 'Critical') or state not in ('Not Started', 'In Progress', 'Completed'):
        abort(400)
    return name, description, priority, state


@app.post('/cases/<int:cid>/tasks')
def tasks(cid):
    case(cid)
    from task_collections import editable
    editable(db(), g.user, cid)
    name, description, priority, _ = task_fields()
    from task_collections import create_task
    task=create_task(db(),g.user,cid,dict(title=name,body=description,priority=priority))
    for image in re.findall(r'assets/(report-image-[a-f0-9]{32}\.png)', description):
        run("UPDATE report_images SET section=? WHERE case_id=? AND name=? AND section='task-draft'",
            (f'task-{task["id"]}', cid, image))
    return redirect(app_url(f'/cases/{cid}?tab=tasks', internal=True))


@app.post('/cases/<int:cid>/tasks/<int:tid>/edit')
def edit_task(cid, tid):
    case(cid)
    name, description, priority, state = task_fields()
    from task_collections import mutate_task
    mutate_task(db(),g.user,cid,tid,dict(title=name,body=description,priority=priority,state=state))
    return redirect(app_url(f'/cases/{cid}?tab=tasks', internal=True))


@app.post('/cases/<int:cid>/tasks/<int:tid>')
def toggle(cid, tid):
    case(cid)
    from task_collections import mutate_task
    task=db().execute('SELECT done FROM tasks WHERE id=? AND case_id=?',(tid,cid)).fetchone()
    if task is None:abort(404)
    mutate_task(db(),g.user,cid,tid,{'state':'Not Started' if task['done'] else 'Completed'})
    return redirect(app_url(f'/cases/{cid}?tab=tasks', internal=True))


@app.post('/cases/<int:cid>/markdown-preview')
def markdown_preview(cid):
    case(cid)
    text = request.form.get('text', '')
    if len(text) > 100000:
        abort(413)
    from markdown_support import markdown_parser
    import html
    renderer = markdown_parser()

    def image(tokens, index, *args):
        token = tokens[index]
        source = token.attrGet('src') or ''
        if re.fullmatch(r'assets/report-image-[a-f0-9]{32}\.png', source):
            return '<img src="' + app_url('/cases/', internal=True)+str(cid)+'/report-images/'+source.split('/')[-1]+'" alt="'+html.escape(token.content, quote=True)+'">'
        return '<span>'+html.escape(token.content)+'</span>'
    renderer.renderer.rules['image'] = image
    return {'html': renderer.render(text)}


@app.post('/cases/<int:cid>/mip')
def scaffold(cid):
    case(cid)
    ensure_package(cid)
    return redirect(app_url(f'/cases/{cid}', internal=True))


@app.route('/cases/<int:cid>/file', methods=['GET', 'POST'])
def file(cid):
    case(cid)
    rel = request.values.get('path', '')
    p = safe_path(cid, rel)
    if request.method=='GET' and request.args.get('download') and rel in ('iocs/indicators.csv','supporting/references.csv'):
        if not has_permission(g.user,'cases:assets',db()):abort(403)
        from package_status import carriers
        derived=carriers(db(),cid,existing=(rel,))
        if rel in derived:
            return send_file(io.BytesIO(derived[rel]),as_attachment=True,download_name=Path(rel).name,mimetype='text/csv')
    if not p.is_file():
        abort(404)
    if p.suffix.lower() == '.yara':
        if not all(has_permission(g.user, permission, db()) for permission in ('cases:read', 'cases:assets')):
            abort(403)
        if request.args.get('download') and request.method == 'GET':
            return send_file(p, as_attachment=True)
        if request.method != 'GET':
            abort(405, description='Edit YARA through Tools to retain version-checked atomic saves.')
        if p.stat().st_size > 100000:
            return send_file(p, as_attachment=True)
        return render_template('yara_preview.html', cid=cid, path=rel,
                               content=p.read_text(encoding='utf-8', errors='replace'))
    generated_stix=p==(package(cid)/'iocs/indicators.stix.json').resolve()
    if generated_stix:
        from indicators import stix_file_is_current
        if not stix_file_is_current(db,cid,p):abort(409,description='STIX is stale or unavailable. Save/correct the Indicators table first.')
    from package_status import GENERATED
    managed = rel in GENERATED
    editable = not managed and not rel.startswith('samples/') and p.suffix.lower() in ('.md', '.txt', '.json', '.csv', '.yml', '.yaml',
                                    '.yar', '.sigma', '.py', '.sh', '.ps1') and p.stat().st_size < 1024*1024 and not generated_stix
    if request.method == 'GET' and request.args.get('ajax')=='1':
        if not editable or rel.startswith('reports/sections/') or rel in ('mappings/mitre-attack.md','mappings/mitre-mbc.md') or not has_permission(g.user,'cases:assets',db()):abort(403)
        return {'content':p.read_text(encoding='utf-8',errors='replace'),'revision':hashlib.sha256(p.read_bytes()).hexdigest()}
    if request.method == 'POST':
        if not has_permission(g.user,'cases:assets',db()):abort(403)
        if not editable:
            abort(400)
        if request.form.get('ajax')=='1' and request.form.get('revision')!=hashlib.sha256(p.read_bytes()).hexdigest():return {'error':'File changed; your draft is retained. Reload before replacing it.'},409
        content = request.form.get('content', '')
        if p.suffix == '.json':
            try:
                json.loads(content)
            except ValueError:
                if request.form.get('ajax')=='1':return {'error':'Invalid JSON; file was not saved.'},400
                flash('Invalid JSON; file was not saved.')
                return redirect(app_url(request.url))
        if p.read_text(encoding='utf-8') != content:
            p.write_text(content, encoding='utf-8')
            mark_pending(cid, rel)
        audit(f'Edited case {cid}: {rel}')
        if request.form.get('ajax')=='1':return {'saved':True,'revision':hashlib.sha256(p.read_bytes()).hexdigest()}
        flash('Saved.')
        return redirect(app_url(f'/cases/{cid}', internal=True))
    if request.args.get('download') or not editable:
        return send_file(p, as_attachment=True)
    return render_template('file.html', c=case(cid), cid=cid, path=rel, content=p.read_text(encoding='utf-8', errors='replace'))


@app.post('/cases/<int:cid>/upload')
def upload(cid):
    case(cid)
    if not has_permission(g.user,'cases:assets',db()):abort(403)
    folder = request.form.get('category') or request.form.get('folder', '')
    if folder not in CATEGORIES:
        abort(400)
    ensure_package(cid)
    f = request.files.get('file')
    name = secure_filename(f.filename if f else '')
    if not name:
        abort(400)
    relative_name = name
    if request.content_length and request.content_length>101*1024*1024:abort(413)
    if folder == 'signatures' and name.lower().endswith('.rules'):
        if not all(has_permission(g.user, p, db()) for p in ('cases:read','cases:assets','cases:update')): abort(403)
        from signature_files import persist, LIMIT, Conflict
        try:
            result = persist(ensure_package(cid), name, f.read(LIMIT+1), db(), cid, request.form.get('description','').strip())
        except (ValueError,OSError,sqlite3.Error) as error:
            audit(f'Signature upload failed case {cid}: {name}: {error}')
            if request.form.get('ajax') == '1': return {'error': str(error)}, 409 if isinstance(error,Conflict) else 400
            flash(str(error)); return redirect(app_url(f'/cases/{cid}', internal=True))
        audit(f'Uploaded signatures case {cid}: {name} -> {result["paths"]}')
        db().commit()
        message = 'Created '+', '.join(result['paths'])+('. Splitting skipped: '+result['notice'] if result['notice'] else '')
        if request.form.get('ajax') == '1': return {'saved':True,'path':result['paths'][0],'paths':result['paths'],'message':message}
        flash(message); return redirect(app_url(f'/cases/{cid}', internal=True))
    if folder == 'samples':
        raw = f.read(100*1024*1024+1)
        if len(raw) > 100*1024*1024:
            abort(413)
        relative_name = name+'.zip'
        target = safe_path(cid, folder+'/'+relative_name)
        if target.exists():
            if request.form.get('ajax')=='1':return {'error':'A sample with that name already exists. Rename the queued file explicitly.'},409
            flash('A sample with that name already exists. Rename it before uploading.')
            return redirect(app_url(f'/cases/{cid}', internal=True))
        import pyzipper
        out = tempfile.SpooledTemporaryFile(max_size=8*1024*1024)
        try:
            with pyzipper.AESZipFile(out, 'w', compression=pyzipper.ZIP_DEFLATED, encryption=pyzipper.WZ_AES) as archive:
                archive.setpassword(sample_archive_password().encode('utf-8'))
                archive.writestr(name, raw)
            out.seek(0)
            with target.open('xb') as destination:
                shutil.copyfileobj(out, destination)
        finally:
            out.close()
    else:
        target = safe_path(cid, folder+'/'+relative_name)
        if target.exists():
            if request.form.get('ajax')=='1':return {'error':'A file with that name already exists. Rename the queued file explicitly.'},409
            flash('A file with that name already exists. Rename it before uploading.')
            return redirect(app_url(f'/cases/{cid}', internal=True))
        with target.open('xb') as out:
            f.save(out)
    from content_metrics import classify_uploaded_asset
    classify_uploaded_asset(db(),cid,folder+'/'+relative_name,target)
    run('INSERT OR REPLACE INTO artifacts VALUES(?,?,?,?)', (cid, folder +
        '/'+relative_name, request.form.get('description', '').strip(), ''))
    mark_pending(cid, folder+'/'+relative_name)
    audit(f'Uploaded case {cid}: {folder}/{relative_name}')
    if request.form.get('ajax') == '1':
        return {'saved': True, 'path': folder+'/'+relative_name}
    flash('Asset added to '+folder+'/')
    return redirect(app_url(f'/cases/{cid}', internal=True))


def mark_pending(cid, rel):
    # Applicability clears only after successful persistence, in CaseSync's transaction.
    pass


@app.post('/cases/<int:cid>/artifact')
def artifact_description(cid):
    case(cid)
    rel = request.form.get('path', '')
    p = safe_path(cid, rel)
    if not p.is_file():
        abort(404)
    run('INSERT OR REPLACE INTO artifacts VALUES(?,?,?,?)',
        (cid, rel, request.form.get('description', ''), ''))
    return redirect(app_url(f'/cases/{cid}', internal=True))


@app.post('/cases/<int:cid>/archive')
def archive(cid):
    c = case(cid)
    root = ensure_package(cid)
    issues = review_issues(cid)
    archive_type = request.form.get('archive_type', 'standard')
    if archive_type not in ('standard', 'raw'):
        abort(400)
    if issues and request.form.get('acknowledge') != '1':
        flash('Resolve pending items or acknowledge them before export.')
        return redirect(app_url(f'/cases/{cid}', internal=True))
    report = root/'reports/malware-analysis-report.md'
    word = root/current_report(c, root)
    if not (word.is_file() and word.stat().st_size > 0) and (not report.exists() or not report.read_text(errors='replace').strip() or report.read_text(errors='replace').strip() == REPORT_TEMPLATE.strip()):
        flash('A completed analysis report is required.')
        return redirect(app_url(f'/cases/{cid}', internal=True))
    if archive_type == 'standard' and not (word.is_file() and word.stat().st_size > 0):
        flash('Generate or upload the Word report before downloading the Standard archive.')
        return redirect(app_url(f'/cases/{cid}?tab=report', internal=True))
    include_samples = request.form.get('include_samples') == '1'
    out, name = backup_helpers['case_backup'](cid, include_samples=include_samples) if archive_type == 'raw' else build_archive(
        cid, archive_type, include_samples=include_samples)
    audit(f'Exported MIP for case {cid}')
    response = send_file(out, as_attachment=True,
                         download_name=name+'.zip', mimetype='application/zip')
    response.call_on_close(out.close)
    return response


def build_archive(cid, archive_type, include_samples=False):
    c = case(cid)
    root = ensure_package(cid)
    issues = review_issues(cid)
    name = mip_archive_name(c, archive_type, include_samples)
    from indicators import load_table as load_indicators, refresh_stix_output
    # Explicit archive generation refreshes derived STIX; download GETs stay pure.
    refresh_stix_output(root/'iocs',load_indicators(db,cid)['sections'])
    statuses = readiness(cid)
    metadata = [{k: a[k] for k in a.keys() if k != 'usage'} for a in db().execute(
        'SELECT * FROM artifacts WHERE case_id=?', (cid,))]
    manifest = {'archive_type': archive_type, 'include_samples': include_samples, 'schema': 'mare-mip/2.0', 'package_id': name, 'title': c['name'], 'case_number': c['number'], 'tlp': c['tlp'], 'external_reference': {
        'system': c['external_system'], 'number': c['external_number']}, 'description': c['description'], 'created_at': c['created'], 'packaged_at': now(), 'readiness': statuses, 'acknowledged_issues': issues, 'artifacts': metadata, 'files': []}
    from standard_package import selected_files
    contents = selected_files(c, root, raw=archive_type=='raw', include_samples=include_samples)
    if archive_type=='standard':
        from package_status import carriers
        contents.update(carriers(db(),cid,existing=contents))
    selected = db().execute(
        "SELECT * FROM notes WHERE case_id=? AND include_export=1 AND note_type='user' ORDER BY id", (cid,)).fetchall()
    if selected and archive_type == 'raw':
        contents['reports/reverse-engineering-notes.md'] = ('# Reverse Engineering Notes\n\n'+c['tlp']+'\n\n'+'\n\n'.join('## '+(
            n['title'] or 'Note')+'\n'+n['author']+' · '+n['created']+'\n\n'+n['body'] for n in selected)).encode()
    text = '# Malware Intelligence Package: ' + \
        c['name']+'\n\n'+c['tlp']+'\n\nCase: '+c['number']+'\n\n' + \
        (c['description'] or '')+'\n\n## Deliverable readiness\n'
    if c['external_number']:
        text += 'External reference: ' + \
            c['external_system']+' '+c['external_number']+'\n\n'
    for r in statuses:
        text += '- '+r['label']+': '+r['status'] + \
            (' — '+r['reason'] if r['reason'] else '')+'\n'
    text += '\n## Artifacts\n'
    for a in metadata:
        if a['path'] in contents:
            text += '- `'+a['path']+'`: '+a['description']+'\n'
    if issues:
        text += '\n## Acknowledged outstanding items\n' + \
            '\n'.join('- '+i for i in issues)+'\n'
    contents['README.md'] = text.encode()
    manifest['artifacts'] = [a for a in metadata if a['path'] in contents]
    import tempfile
    out = tempfile.SpooledTemporaryFile(max_size=8*1024*1024)
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
        for folder in CATEGORIES:
            directory = root/folder
            z.writestr(source_info(directory, name+'/'+folder+'/') if directory.is_dir() else generated_info(name+'/'+folder+'/'), b'')
        for rel, content in contents.items():
            digest = hashlib.sha256()
            size = 0
            info = source_info(content, name+'/'+rel) if isinstance(content, Path) else generated_info(name+'/'+rel)
            with z.open(info, 'w') as destination:
                if isinstance(content, Path):
                    with content.open('rb') as source:
                        while True:
                            chunk = source.read(1024*1024)
                            if not chunk:
                                break
                            destination.write(chunk)
                            digest.update(chunk)
                            size += len(chunk)
                else:
                    destination.write(content)
                    digest.update(content)
                    size = len(content)
            manifest['files'].append(
                {'path': rel, 'sha256': digest.hexdigest(), 'size': size})
        z.writestr(generated_info(name+'/manifest.json'), json.dumps(manifest, indent=2))
    out.seek(0)
    if archive_type == 'standard':
        try:
            inputs = completion_summary.input_fingerprint(
                case_sync.snapshot(cid), c, root, 'mip', include_samples)
            completion_summary.save_export(db(), c, 'mip', {
                'filename': name + '.zip', 'inputs': inputs, 'include_samples': include_samples,
            })
        except (ValueError, OSError):
            app.logger.exception('Could not track Standard MIP export for Case %s', cid)
    return out, name


@app.route('/users', methods=['GET', 'POST'])
@app.route('/settings/users', methods=['GET', 'POST'])
@admin
def users():
    if request.method == 'GET' and request.path == '/users':
        return legacy_redirect('users')
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        role = request.form.get('role')
        if not re.fullmatch(r'[A-Za-z0-9_.-]{3,64}', username) or role not in ('User', 'Administrator'):
            abort(400)
        pw = temporary()
        try:
            run('INSERT INTO users(username,password,role) VALUES(?,?,?)',
                (username, generate_password_hash(pw), role))
            audit('Created user '+username)
            flash(f'Temporary password for {username}: {pw}')
            return redirect(app_url(saved_destination(url_for('users'))))
        except sqlite3.IntegrityError:
            flash('Username already exists.')
        return redirect(app_url(url_for('users')))
    return render_template('users.html', users=db().execute('SELECT * FROM users ORDER BY username').fetchall())


def temporary(): return ''.join(secrets.choice(
    'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789') for _ in range(12))


@app.post('/users/<int:uid>/<action>')
@admin
def user_action(uid, action):
    u = db().execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
    if not u:
        abort(404)
    if uid == g.user['id']:
        flash('Use Settings for your own account.')
        return redirect(app_url(url_for('users')))
    if u['role'] == 'Administrator' and u['active'] and action in ('toggle', 'delete') and db().execute("SELECT count(*) FROM users WHERE role='Administrator' AND active=1").fetchone()[0] <= 1:
        abort(400)
    if action == 'toggle':
        run('UPDATE users SET active=1-active,version=version+1 WHERE id=?', (uid,))
    elif action == 'reset':
        pw = temporary()
        run('UPDATE users SET password=?,forced=1,version=version+1 WHERE id=?',
            (generate_password_hash(pw), uid))
        flash(f'Temporary password for {u["username"]}: {pw}')
    elif action == 'delete':
        run('UPDATE cases SET owner=NULL WHERE owner=?', (uid,))
        run('DELETE FROM drafts WHERE user_id=?', (uid,))
        run('UPDATE cases SET creator=NULL WHERE creator=?', (uid,))
        run('DELETE FROM users WHERE id=?', (uid,))
    else:
        abort(404)
    audit(f'{action} user {u["username"]}')
    return redirect(app_url(url_for('users')))


@app.get('/audit')
@app.get('/settings/audit')
@admin
def audit_view():
    if request.path == '/audit':
        return legacy_redirect('audit_view')
    actors = [row['actor'] for row in db().execute(
        "SELECT DISTINCT actor FROM audit WHERE actor IS NOT NULL AND actor!='' ORDER BY actor")]
    selected_actor = request.args.get('actor', '')
    query = 'SELECT * FROM audit'
    args = ()
    if selected_actor:
        query += ' WHERE actor=?'
        args = (selected_actor,)
    events = db().execute(query+' ORDER BY id DESC LIMIT 500', args).fetchall()
    grouped = {}
    for event in events:
        created = event['created'] or ''
        day = created[:10] if len(created) >= 10 else 'Unknown date'
        grouped.setdefault(day, []).append(event)
    days = [{'date': day, 'events': items} for day, items in grouped.items()]
    return render_template('audit.html', actors=actors, selected_actor=selected_actor, days=days)


@app.get('/audit/export.csv')
@admin
def audit_export_csv():
    actor = request.args.get('actor', '')
    query = 'SELECT created,actor,action FROM audit'
    args = ()
    if actor:
        query += ' WHERE actor=?'
        args = (actor,)
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(['Time (UTC)', 'User', 'Action'])
    for event in db().execute(query+' ORDER BY id DESC', args):
        writer.writerow([event['created'], event['actor'], event['action']])
    data = io.BytesIO(output.getvalue().encode('utf-8-sig'))
    return send_file(data, as_attachment=True, download_name='audit-events.csv', mimetype='text/csv')


@app.get('/audit/export-all.zip')
@admin
def audit_export_all_zip():
    output = tempfile.SpooledTemporaryFile(max_size=8*1024*1024)
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        with archive.open('audit-events.csv', 'w') as csv_bytes:
            text = io.TextIOWrapper(
                csv_bytes, encoding='utf-8-sig', newline='')
            try:
                writer = csv.writer(text)
                writer.writerow(['Time (UTC)', 'User', 'Action'])
                for event in db().execute('SELECT created,actor,action FROM audit ORDER BY id DESC'):
                    writer.writerow(
                        [event['created'], event['actor'], event['action']])
                text.flush()
            finally:
                text.detach()
    output.seek(0)
    response = send_file(output, as_attachment=True,
                         download_name='audit-events-all.zip', mimetype='application/zip')
    response.call_on_close(output.close)
    return response


@app.cli.command('create-admin')
def create_admin():
    import click
    username = click.prompt('Username')
    password = click.prompt('Password (12+ characters)',
                            hide_input=True, confirmation_prompt=True)
    if len(password) < 12:
        raise click.ClickException('Minimum 12 characters')
    try:
        run("INSERT INTO users(username,password,role,forced) VALUES(?,?,'Administrator',0)",
            (username, generate_password_hash(password)))
    except sqlite3.IntegrityError:
        raise click.ClickException('Username already exists')
    click.echo('Administrator created.')


register_indicators(app, ROOT, db, case, package,
                    ensure_package, mark_pending, audit)
register_user_features(app, db, now, audit)
vt_assessment = register_vt_assessment(app, db, case, now)
register_dropzone(app, db, case, now, audit)
register_references(app, db, case, ensure_package, mark_pending, audit)
asset_helpers = register_assets(
    app, db, case, package, ensure_package, safe_path, mark_pending, audit)
report_helpers = register_reporting(
    app, ROOT, db, run, case, package, ensure_package, mark_pending, audit, now)

backup_helpers = register_backups(
    app, ROOT, db, case, package, ensure_package, build_archive, allocate_case_number, audit, now)

register_api(app, db, run, case, package, ensure_package, now, audit, allocate_case_number, external_reference, sample_archive_password,
             mark_pending, readiness, review_issues, STAGES, safe_path, build_archive, report_helpers, asset_helpers, backup_helpers, metrics_data, vt_assessment)

register_tools(app, db)
from analyst_tools import require_tool
from snort_tool import register_snort
register_snort(app, db, require_tool, ROOT, case, ensure_package, audit)
from yara_tool import register_yara
register_yara(app, db, require_tool, ROOT, case, ensure_package, audit, safe_path)
register_navigation(app)
from dashboard_directory import register_dashboard_directory
register_dashboard_directory(app, db)
register_settings(app, db)

register_search(app, ROOT, db, CASE_QUERY, STAGES)

register_tags(app, db, case)

from malware_families import register_families
register_families(app, db, ROOT)
from threat_actors import register_actors
register_actors(app, db, ROOT)
from data_explorer import register_explorer
register_explorer(app, db, ROOT)

with app.app_context():
    db().execute('CREATE INDEX IF NOT EXISTS history_case_sequence ON history(case_id,id)')
    db().commit()

from cases_dashboard import register_dashboard
app.config['DISPLAY_TIMEZONE'] = os.environ.get('MARE_DISPLAY_TIMEZONE', 'UTC')
register_dashboard(app, db)
from family_dashboard import register_family_dashboard
register_family_dashboard(app, db)
from actor_dashboard import register_actor_dashboard
register_actor_dashboard(app, db)

from task_collection_routes import register as register_task_collections
register_task_collections(app, db)

from backups import validate_metadata
from import_sync import ImportSync
case_sync = CaseSync(app, ROOT, db, backup_helpers['case_metadata'], validate_metadata)
ImportSync(app, ROOT, db, case_sync, backup_helpers, allocate_case_number, now)

from backup_workspace import BackupWorkspace
from retired_plugins import retire as retire_plugins
with app.app_context():
    retire_plugins(db(), live=True)
os.close(backup_bootstrap_fd)
from content_metrics_dashboard import register as register_content_metrics
register_content_metrics(app, db, ROOT)
from case_notes import initialize as initialize_notes, baseline as baseline_notes, register as register_notes
register_notes(app,db)
with app.app_context():
    from package_status import initialize as initialize_package_status
    initialize_package_status(db(), ROOT)
    initialize_notes(db())
    for row in db().execute("SELECT id FROM cases").fetchall():
        baseline_notes(db(),row[0])
    db().commit()
from help_guide import register as register_help
register_help(app, db, audit)
BackupWorkspace(app, ROOT, db, backup_helpers)

from package_register import register as register_package
register_package(app, db, case, package, safe_path)

from api_extensions import register_api_extensions
register_api_extensions(app, db)

from developer_pages import register_developer_pages
from application_shell import register_shell
register_developer_pages(app, db)
register_shell(app, db)



from historical_recovery import register as register_historical_recovery
register_historical_recovery(app, db, backup_helpers)

configure_base_path(app)

if __name__ == '__main__':
    app.run(host='127.0.0.1', port=8000)
