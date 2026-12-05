"""Account settings and metadata-only case acquisition workflow."""
import json
import os
import re
import sqlite3
from datetime import datetime
from uuid import uuid4

from flask import abort, flash, g, redirect, request, url_for

from authorization import has_permission
from case_tlp import METADATA as TLP_DESIGNATIONS
from dropzone_client import PROBE_ENDPOINT, DropZoneClient, DropZoneError, destination, details_url, identifier, job_metadata
from indicators import load_table
from settings_navigation import saved_destination
from user_features import CredentialError, credential, enabled, master_key, render_account_features, seal
from vt_assessment import current_reports, extract_file_hash, snapshot

FEATURE = 'dropzone'
BLOCKING = ('uncertain', 'pending', 'confirmed')
WRITE_PERMISSIONS = ('cases:update', 'indicators:write')


def initialize(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS dropzone_settings (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            origin TEXT NOT NULL, credential_version TEXT, verified TEXT
        );
        CREATE TABLE IF NOT EXISTS dropzone_requests (
            id TEXT PRIMARY KEY,
            case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
            indicator_id TEXT NOT NULL, algorithm TEXT NOT NULL, digest TEXT NOT NULL,
            origin TEXT NOT NULL, requester TEXT NOT NULL, actor TEXT NOT NULL,
            credential_version TEXT, requested TEXT NOT NULL, job_id TEXT,
            state TEXT NOT NULL, file_id TEXT, file_url TEXT, confirmed TEXT, error TEXT,
            detached INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS dropzone_requests_case ON dropzone_requests(case_id);
        CREATE UNIQUE INDEX IF NOT EXISTS dropzone_block_duplicate
        ON dropzone_requests(case_id, origin, digest)
        WHERE state IN ('pending', 'uncertain') OR (state='confirmed' AND detached=0);
    """)


def policy(*, allow_http=False):
    """Return the administrator's explicitly approved internal DropZone origins."""
    approved = set()
    for entry in os.environ.get('MWS_DROPZONE_DESTINATIONS', '').split(','):
        origin, separator, labels = entry.strip().partition('=')
        # Existing installations may still use origin=TLP:LABEL entries.
        if separator and not all(label.strip() in TLP_DESIGNATIONS for label in labels.split('|')):
            continue
        try:
            approved.add(destination(origin.strip(), allow_http=allow_http))
        except ValueError:
            continue
    return approved


def settings(connection, user):
    row = connection.execute('SELECT * FROM dropzone_settings WHERE user_id=?', (user['id'],)).fetchone()
    return {
        'origin': row['origin'] if row else '',
        'configured': bool(row and row['credential_version']),
        'credential_version': row['credential_version'] if row else None,
        'verified': row['verified'] if row else None,
        'enabled': enabled(connection, user['id'], FEATURE),
    }


def entries(sections):
    for entry, key, _ in snapshot(sections):
        if entry['indicator_id'] and key:
            algorithm, digest = extract_file_hash(entry['type'], entry['value'])
            yield entry, algorithm, digest


def detach_changed(connection, cid, sections, actor, stamp):
    live = {entry['indicator_id']: (algorithm, digest) for entry, algorithm, digest in entries(sections)}
    rows = connection.execute('SELECT * FROM dropzone_requests WHERE case_id=? AND detached=0', (cid,)).fetchall()
    for row in rows:
        if live.get(row['indicator_id']) != (row['algorithm'], row['digest']):
            connection.execute('UPDATE dropzone_requests SET detached=1 WHERE id=?', (row['id'],))
            if row['state'] == 'confirmed':
                connection.execute('INSERT INTO audit(actor,action,created) VALUES(?,?,?)',
                                   (actor, f'DropZone association removed for case {cid}, request {row["id"]}', stamp))


def export_associations(connection, cid, sections):
    live = {entry['indicator_id']: (algorithm, digest) for entry, algorithm, digest in entries(sections)}
    fields = ('indicator_id', 'algorithm', 'digest', 'origin', 'requester', 'actor', 'requested',
              'job_id', 'file_id', 'file_url', 'confirmed')
    return [{field: row[field] for field in fields} for row in connection.execute(
        "SELECT * FROM dropzone_requests WHERE case_id=? AND state='confirmed' AND detached=0", (cid,)
    ) if live.get(row['indicator_id']) == (row['algorithm'], row['digest'])]


def validate_associations(records, sections):
    live = {entry['indicator_id']: (algorithm, digest) for entry, algorithm, digest in entries(sections)}
    if not isinstance(records, list) or len(records) > 10000:
        raise ValueError('Invalid DropZone associations.')
    seen, clean = set(), []
    fields = ('indicator_id', 'algorithm', 'digest', 'origin', 'requester', 'actor', 'requested',
              'job_id', 'file_id', 'file_url', 'confirmed')
    for row in records:
        if not isinstance(row, dict) or set(row) != set(fields) or any(
            not isinstance(row[field], str) or not 0 < len(row[field]) <= 500 for field in fields
        ):
            raise ValueError('Invalid DropZone association metadata.')
        key = row['origin'], row['digest']
        for field in ('job_id', 'file_id'):
            identifier(row[field])
        if (live.get(row['indicator_id']) != (row['algorithm'], row['digest']) or key in seen or
                not re.fullmatch(r'[0-9a-f]{32}', row['requester']) or
                destination(row['origin'], allow_http=True) != row['origin'] or
                details_url(row['origin'], row['file_id'], allow_http=True) != row['file_url'] or
                any(datetime.fromisoformat(row[field]).utcoffset() is None for field in ('requested', 'confirmed'))):
            raise ValueError('Invalid DropZone association identity, URL or timestamp.')
        seen.add(key)
        clean.append(tuple(row[field] for field in fields))
    return clean


def restore_associations(connection, cid, records, sections):
    live = {entry['indicator_id']: (algorithm, digest) for entry, algorithm, digest in entries(sections)}
    connection.executemany("""
        INSERT INTO dropzone_requests
        (id, case_id, indicator_id, algorithm, digest, origin, requester, actor, requested,
         job_id, file_id, file_url, confirmed, state)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'confirmed')
        ON CONFLICT DO NOTHING
    """, [(str(uuid4()), cid, *record) for record in records if live.get(record[0]) == record[1:3]])



def export_unresolved(connection, cid):
    fields = ('indicator_id', 'algorithm', 'digest', 'origin', 'requester', 'actor', 'requested', 'job_id', 'state')
    return [{field: row[field] for field in fields} for row in connection.execute("""
        SELECT * FROM dropzone_requests WHERE case_id=? AND state IN ('pending', 'uncertain') ORDER BY rowid
    """, (cid,))]


def validate_unresolved(records):
    if not isinstance(records, list) or len(records) > 10000:
        raise ValueError('Invalid unresolved DropZone requests.')
    fields = ('indicator_id', 'algorithm', 'digest', 'origin', 'requester', 'actor', 'requested', 'job_id', 'state')
    clean, seen = [], set()
    for row in records:
        if not isinstance(row, dict) or set(row) != set(fields) or any(
            not isinstance(row[field], str) or not 0 < len(row[field]) <= 500 for field in fields if field != 'job_id'
        ):
            raise ValueError('Invalid unresolved DropZone request.')
        if not row['indicator_id'].startswith('indicator--'):
            raise ValueError('Invalid DropZone indicator identity.')
        identifier(row['indicator_id'][11:])
        if row['job_id'] is not None:
            identifier(row['job_id'])
        key = row['origin'], row['digest']
        if (row['state'] not in ('pending', 'uncertain') or
                not re.fullmatch(r'[0-9a-f]{32}', row['requester']) or
                (row['state'] == 'pending' and row['job_id'] is None) or key in seen or
                extract_file_hash(row['algorithm'], row['digest']) != (row['algorithm'], row['digest']) or
                destination(row['origin'], allow_http=True) != row['origin'] or datetime.fromisoformat(row['requested']).utcoffset() is None):
            raise ValueError('Invalid unresolved DropZone request identity or state.')
        seen.add(key)
        clean.append(tuple(row[field] for field in fields))
    return clean


def restore_unresolved(connection, cid, records, sections):
    live = {entry['indicator_id']: (algorithm, digest) for entry, algorithm, digest in entries(sections)}
    connection.executemany("""
        INSERT INTO dropzone_requests
        (id, case_id, indicator_id, algorithm, digest, origin, requester, actor, requested, job_id, state, detached)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT DO NOTHING
    """, [(str(uuid4()), cid, *record, int(live.get(record[0]) != record[1:3])) for record in records])


def register_dropzone(app, db, case, now, audit):
    logger = app.logger.getChild('dropzone')
    logger.setLevel('INFO')
    logger.info('DropZone HTTP development support is %s (MWS_DROPZONE_ALLOW_HTTP).',
                'enabled' if app.config['MWS_DROPZONE_ALLOW_HTTP'] else 'disabled')
    if app.config['MWS_DROPZONE_VERIFY_TLS']:
        logger.info('DropZone TLS certificate verification: enabled')
    else:
        logger.warning('DropZone TLS certificate verification: disabled by administrator configuration')
    with app.app_context():
        initialize(db())

    def allow_http():
        return app.config['MWS_DROPZONE_ALLOW_HTTP']

    def destinations():
        return policy(allow_http=allow_http())

    def client(origin, token):
        if origin not in destinations():
            raise ValueError('This DropZone destination is absent from the administrator’s approved list.')

        def timeout(name, fallback):
            try:
                return min(10, max(1, float(os.environ.get(name, fallback))))
            except ValueError:
                return fallback
        return DropZoneClient(origin, token, timeout('MWS_DROPZONE_CONNECT_TIMEOUT', 4),
                              timeout('MWS_DROPZONE_READ_TIMEOUT', 6), allow_http=allow_http(),
                              verify_tls=app.config['MWS_DROPZONE_VERIFY_TLS'])

    def saved_token():
        try:
            return credential(db(), g.user, FEATURE)
        except CredentialError:
            raise ValueError('Save a usable DropZone API token in Features.') from None

    def entered_token():
        value = request.form.get('api_token', '').strip()
        if value and (len(value) > 512 or not value.isascii() or not value.isprintable() or ' ' in value):
            raise ValueError('Enter a valid DropZone API token.')
        return value

    @app.post('/account/features/dropzone')
    def save_dropzone_settings():
        uid = g.user['id']
        operation = request.form.get('operation')
        if operation not in ('save', 'remove'):
            abort(400)
        active = request.form.get('enabled') == '1'
        value = request.form.get('origin', '').strip()
        draft = {'enabled': active, 'origin': value[:300]}
        app.logger.info('DropZone settings save attempted user_id=%s operation=%s', uid, operation)
        try:
            with db() as connection:
                connection.execute('BEGIN IMMEDIATE')
                saved = settings(connection, g.user)
                if operation == 'remove':
                    connection.execute('DELETE FROM user_feature_credentials WHERE user_id=? AND feature_key=?',
                                       (uid, FEATURE))
                    connection.execute('UPDATE dropzone_settings SET credential_version=NULL, verified=NULL WHERE user_id=?', (uid,))
                elif operation == 'save':
                    token = entered_token()
                    # A user can disable a saved destination after its transport policy changes.
                    if not active and not token and value == saved['origin']:
                        origin = saved['origin']
                    else:
                        origin = destination(value, allow_http=allow_http()) if value else ''
                    if origin and origin not in destinations() and (active or token or origin != saved['origin']):
                        raise ValueError('This DropZone destination is absent from the administrator’s approved list.')
                    if not origin and (active or token):
                        raise ValueError('Enter an approved DropZone server origin.')
                    if saved['configured'] and origin != saved['origin'] and not token:
                        raise ValueError('Enter a token for the new destination or remove the saved token first.')
                    stamp = now()
                    connection.execute("""
                        INSERT INTO user_feature_settings VALUES(?,?,?,?,?)
                        ON CONFLICT(user_id,feature_key) DO UPDATE SET enabled=excluded.enabled, updated_at=excluded.updated_at
                    """, (uid, FEATURE, int(active), stamp, stamp))
                    version = saved['credential_version']
                    if token:
                        version = str(uuid4())
                        if saved['configured'] and origin == saved['origin']:
                            try:
                                if token == saved_token():
                                    version = saved['credential_version']
                            except ValueError:
                                pass
                        ciphertext = seal(master_key(), g.user['user_uuid'], FEATURE, token)
                        connection.execute('INSERT OR REPLACE INTO user_feature_credentials VALUES(?,?,?,?)',
                                           (uid, FEATURE, ciphertext, stamp))
                    verified = saved['verified'] if version == saved['credential_version'] and origin == saved['origin'] else None
                    connection.execute('INSERT OR REPLACE INTO dropzone_settings VALUES(?,?,?,?)',
                                       (uid, origin, version, verified))
                connection.execute('INSERT INTO audit(actor,action,created) VALUES(?,?,?)', (
                    g.user['username'],
                    'Updated own DropZone feature settings' if operation == 'save' else 'Removed own DropZone credential',
                    now(),
                ))
        except (ValueError, sqlite3.Error) as error:
            app.logger.warning('DropZone settings save failed user_id=%s category=%s', uid, type(error).__name__)
            message = str(error) if isinstance(error, ValueError) else 'DropZone settings could not be saved. Try again.'
            return render_account_features(db(), dropzone_draft=draft if operation == 'save' else None,
                                           dropzone_error=message, status=400 if isinstance(error, ValueError) else 503)
        app.logger.info('DropZone settings save succeeded user_id=%s operation=%s', uid, operation)
        flash('DropZone settings saved.' if operation == 'save' else 'DropZone token removed.')
        return redirect(saved_destination(url_for('account_features')), 303)

    @app.post('/account/features/dropzone/test')
    def test_dropzone_connection():
        uid = g.user['id']
        app.logger.info('DropZone connection test initiated user_id=%s', uid)
        try:
            with db() as connection:
                connection.execute('BEGIN')
                saved = settings(connection, g.user)
                value = request.form.get('origin', saved['origin']).strip()
                if not value:
                    raise ValueError('Enter a DropZone server URL.')
                origin = destination(value, allow_http=allow_http())
                if origin not in destinations():
                    raise ValueError('This DropZone destination is absent from the administrator’s approved list.')
                token = entered_token()
                if not token and origin != saved['origin']:
                    raise ValueError('Enter a DropZone API token for this destination.')
                verified_saved_token = not token
                if not token:
                    if not saved['configured']:
                        raise ValueError('Enter a DropZone API token.')
                    token = saved_token()
                elif saved['configured'] and origin == saved['origin']:
                    try:
                        verified_saved_token = token == saved_token()
                    except ValueError:
                        pass
            upstream_status = client(origin, token).verify()
        except ValueError as error:
            upstream_status = error.status if isinstance(error, DropZoneError) else None
            category = error.code if isinstance(error, DropZoneError) else 'invalid_configuration'
            app.logger.info('DropZone connection test failed user_id=%s method=GET endpoint=%s upstream_status=%s category=%s',
                            uid, PROBE_ENDPOINT, upstream_status, category)
            audit('DropZone connection test failed')
            return {'message': str(error)}, 400, {'Cache-Control': 'no-store'}
        verified = None
        if verified_saved_token:
            stamp = now()
            with db() as connection:
                if connection.execute("""
                    UPDATE dropzone_settings SET verified=? WHERE user_id=? AND origin=? AND credential_version=?
                """, (stamp, g.user['id'], origin, saved['credential_version'])).rowcount:
                    verified = stamp
        audit('DropZone connection test succeeded')
        app.logger.info('DropZone connection test succeeded user_id=%s method=GET endpoint=%s upstream_status=%s saved=%s',
                        uid, PROBE_ENDPOINT, upstream_status, bool(verified))
        message = ('Connection successful. DropZone accepted the token for acquisition status access.'
                   if verified else 'Connection successful for entered settings. Saved verification is unchanged.')
        return {'message': message, 'verified': verified}, 200, {
            'Cache-Control': 'no-store'
        }

    def check(cid):
        if not all(has_permission(g.user, permission, db()) for permission in ('cases:read', 'indicators:read')):
            abort(403)
        return case(cid)

    def may_write():
        return all(has_permission(g.user, permission, db()) for permission in WRITE_PERMISSIONS)

    def readiness(current, saved):
        if not saved['enabled']:
            return 'Enable DropZone Integration in User Settings → Features.'
        if not may_write():
            return 'You need case and indicator write permissions.'
        if current['stage'] not in (1, 2) or (current['owner_required'] and not current['owner_active']):
            return 'Start or reopen analysis and satisfy case ownership requirements.'
        if not saved['configured']:
            return 'Configure your DropZone destination and token in Features.'
        try:
            origin = destination(saved['origin'], allow_http=allow_http())
        except ValueError as error:
            return str(error)
        if origin not in destinations():
            return 'This DropZone destination is not approved as an internal service by the administrator.'
        try:
            saved_token()
        except ValueError as error:
            return str(error)
        return None

    def confirmed_url(row):
        if row and row['state'] == 'confirmed' and row['origin'] in destinations():
            try:
                if details_url(row['origin'], row['file_id'], allow_http=allow_http()) == row['file_url']:
                    return row['file_url']
            except ValueError:
                pass
        return None

    def case_rows(cid, saved):
        sections = load_table(db, cid)['sections']
        attempts = {entry['indicator_id']: (
            json.loads(row['attempt'])['state'] if row['attempt'] else 'found'
        ) for entry, row in current_reports(db(), cid, snapshot(sections))}
        history = db().execute('SELECT * FROM dropzone_requests WHERE case_id=? ORDER BY rowid DESC', (cid,)).fetchall()
        latest, blocked = {}, {}
        for row in history:
            if not row['detached']:
                latest.setdefault((row['indicator_id'], row['algorithm'], row['digest']), row)
            if row['state'] in BLOCKING and (not row['detached'] or row['state'] != 'confirmed'):
                blocked[(row['origin'], row['digest'])] = row
        rows = []
        for entry, algorithm, digest in entries(sections):
            key = entry['indicator_id'], algorithm, digest
            row = latest.get(key)
            duplicate = blocked.get((saved['origin'], digest))
            rows.append({
                **entry, 'algorithm': algorithm, 'digest': digest, 'vt': attempts.get(entry['indicator_id'], 'not_assessed'),
                'state': row['state'] if row else None, 'error': row['error'] if row else None,
                'url': confirmed_url(row),
                'blocked': bool(duplicate or (row and row['state'] in BLOCKING)),
            })
        return rows

    def can_poll(row, saved):
        return (row['state'] == 'pending' and row['job_id'] and row['requester'] == g.user['user_uuid'] and
                row['origin'] == saved['origin'] and row['origin'] in destinations() and
                row['credential_version'] and row['credential_version'] == saved['credential_version'])

    @app.get('/cases/<int:cid>/indicators/dropzone')
    def dropzone_status(cid):
        current = check(cid)
        saved = settings(db(), g.user)
        pending = [row['id'] for row in db().execute('SELECT * FROM dropzone_requests WHERE case_id=?', (cid,))
                   if may_write() and can_poll(row, saved)]
        history = [dict(row) for row in db().execute('''
            SELECT digest, origin, requested, state, error, detached
            FROM dropzone_requests WHERE case_id=? ORDER BY rowid DESC LIMIT 100
        ''', (cid,))]
        return {'rows': case_rows(cid, saved), 'pending': pending, 'history': history,
                'origin': saved['origin'], 'tlp': current['tlp'],
                'reason': readiness(current, saved)}, 200, {'Cache-Control': 'no-store'}

    def update(row, result):
        job, state, file_id, code = result
        url = details_url(row['origin'], file_id, allow_http=allow_http()) if file_id else None
        stamp = now()
        with db() as connection:
            changed = connection.execute("""
                UPDATE dropzone_requests SET job_id=?, state=?, file_id=?, file_url=?, confirmed=?, error=?
                WHERE id=? AND state=?
            """, (job, state, file_id, url, stamp if file_id else None, code, row['id'], row['state'])).rowcount
            if changed and (state != 'pending' or row['state'] != 'pending'):
                connection.execute('INSERT INTO audit(actor,action,created) VALUES(?,?,?)',
                                   (g.user['username'], f'DropZone request {row["id"]} {state} in case {row["case_id"]}', stamp))
        return {'state': state, 'error': code}

    @app.post('/cases/<int:cid>/indicators/dropzone')
    def dropzone_submit(cid):
        check(cid)
        with db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            current = case(cid)
            saved = settings(connection, g.user)
            reason = readiness(current, saved)
            if reason:
                return {'error': reason}, 403
            if (request.form.get('confirmed') != '1' or request.form.get('origin') != saved['origin'] or
                    request.form.get('tlp') != current['tlp']):
                return {'error': 'Review and confirm the current destination and TLP designation.'}, 409
            selected = next((row for row in case_rows(cid, saved)
                             if row['indicator_id'] == request.form.get('indicator_id')), None)
            if (not selected or selected['vt'] != 'found' or selected['blocked'] or
                    selected['digest'] != request.form.get('digest')):
                return {'error': 'The indicator is no longer eligible or already has a DropZone request.'}, 409
            try:
                api = client(saved['origin'], saved_token())
            except ValueError as error:
                return {'error': str(error), 'state': 'not_sent'}, 400
            local_id, stamp = str(uuid4()), now()
            connection.execute("""
                INSERT INTO dropzone_requests
                (id, case_id, indicator_id, algorithm, digest, origin, requester, actor,
                 credential_version, requested, state, error)
                VALUES (?,?,?,?,?,?,?,?,?,?,'uncertain','response_unconfirmed')
            """, (local_id, cid, selected['indicator_id'], selected['algorithm'], selected['digest'], saved['origin'],
                  g.user['user_uuid'], g.user['username'], saved['credential_version'], stamp))
            connection.execute('INSERT INTO audit(actor,action,created) VALUES(?,?,?)',
                               (g.user['username'], f'Confirmed DropZone submission {local_id} for case {cid}; outcome initially uncertain', stamp))
        row = connection.execute('SELECT * FROM dropzone_requests WHERE id=?', (local_id,)).fetchone()
        if row is None:
            return {'error': 'The case was removed before submission.', 'state': 'not_sent'}, 409
        try:
            body = api.submit(row['digest'])
            return update(row, job_metadata(body, row['origin'], row['algorithm'], row['digest']))
        except DropZoneError as error:
            # Only documented, structured rejection responses establish that enqueue was refused.
            rejected = error.code in {
                'authentication_required', 'permission_denied', 'invalid_hash', 'unsupported_provider',
                'user_busy', 'queue_full', 'invalid_credentials', 'provider_permissions', 'disabled',
                'missing_credentials', 'credential_unavailable', 'unavailable',
            } and error.status in (401, 403, 422, 429, 502, 503)
            return update(row, (None, 'rejected' if rejected else 'uncertain', None, error.code))
        except ValueError:
            return update(row, (None, 'uncertain', None, 'invalid_job_metadata'))

    @app.post('/cases/<int:cid>/indicators/dropzone/status')
    def dropzone_poll(cid):
        check(cid)
        if not may_write():
            abort(403)
        try:
            with db() as connection:
                connection.execute('BEGIN')
                row = connection.execute('SELECT * FROM dropzone_requests WHERE case_id=? AND id=?',
                                         (cid, request.form.get('request_id', ''))).fetchone()
                saved = settings(connection, g.user)
                if not row or not can_poll(row, saved):
                    abort(404)
                token = saved_token()
            api = client(row['origin'], token)
            body = api.status(row['job_id'])
            return update(row, job_metadata(body, row['origin'], row['algorithm'], row['digest'], row['job_id']))
        except ValueError:
            audit(f'DropZone status verification failed for case {cid}, request {row["id"]}')
            return {'error': 'Unable to verify this DropZone request with the original token.'}, 502
