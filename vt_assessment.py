"""Read-only VirusTotal assessment of saved case indicators."""
import base64
import fcntl
import ipaddress
import json
import logging
import os
import re
import sqlite3
import ssl
import threading
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import (HTTPSHandler, HTTPRedirectHandler, Request, build_opener as urllib_opener,
                            getproxies, proxy_bypass)

import certifi

from flask import abort, flash, g, redirect, url_for

from user_features import CredentialError, credential, enabled

from authorization import has_permission
from indicator_types import canonical_type, components
from indicators import load_table

VT_ORIGIN = 'https://www.virustotal.com'
HASH_LENGTHS = {'md5': 32, 'sha1': 40, 'sha256': 64}
IP_ALIASES = {'ip', 'ipv4', 'ipv6', 'ipv4-addr', 'ipv6-addr'}
ACTIVE = ('queued', 'running')
LOGGER = logging.getLogger('app.virustotal')
LOGGER.setLevel(logging.INFO)
KNOWN_API_ERRORS = {
    'AuthenticationRequiredError', 'WrongCredentialsError', 'UserNotActiveError',
    'ForbiddenError', 'NotFoundError', 'QuotaExceededError', 'TooManyRequestsError',
    'TransientError', 'DeadlineExceededError', 'BadRequestError', 'InvalidArgumentError',
}
NOT_FOUND = 'The requested resource was not found in VirusTotal.'
INTERNAL_ERROR = 'An internal VirusTotal integration error occurred. Review the application logs.'


def is_hex(value, length):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{%d}' % length, value) is not None


NO_HASHES = ('No supported file hashes were found in this case. VirusTotal Assessment supports '
             'MD5, SHA1, and SHA256 indicators, including filename composites.')


def file_hash_algorithm(kind):
    algorithm = (kind or '').removeprefix('filename|')
    return algorithm if algorithm in HASH_LENGTHS else None


def extract_file_hash(indicator_type, value):
    """Return the algorithm and normalized hash, or None for unsupported types."""
    kind = canonical_type(indicator_type)
    algorithm = file_hash_algorithm(kind)
    if not algorithm:
        return None
    if kind != algorithm:
        filename, separator, value = value.rpartition('|')
        if not separator or not filename.strip():
            raise ValueError('Invalid filename and hash composite.')
    value = value.strip().lower()
    if not is_hex(value, HASH_LENGTHS[algorithm]):
        raise ValueError('Invalid file hash.')
    return algorithm, value


def observable(row):
    file_hash = extract_file_hash(row[0], row[1])
    return ('files', file_hash[1]) if file_hash else None


def legacy_observable(row):
    """Resolve historical network report associations for portable archives."""
    kind = canonical_type(row[0])
    if file_hash_algorithm(kind):
        return observable(row)
    raw_kind = row[0].strip().lower()
    if kind in ('ip-src', 'ip-dst') or raw_kind in IP_ALIASES:
        version, address = components('ip-src', row[1])
        parsed = ipaddress.ip_address(address)
        if getattr(parsed, 'scope_id', None):
            raise ValueError('Use an IP address without a scope identifier.')
        if raw_kind in IP_ALIASES - {'ip'} and not raw_kind.startswith(version[:4]):
            raise ValueError('IP version does not match the indicator type.')
        return 'ip_addresses', address
    if kind in ('domain', 'hostname'):
        return 'domains', components(kind, row[1])[0]
    if kind in ('url', 'uri', 'link'):
        value = components('url', row[1])[0]
        if urlsplit(value).username is not None:
            raise ValueError('URLs containing credentials are excluded.')
        return 'urls', base64.urlsafe_b64encode(value.encode()).decode().rstrip('=')
    return None


def snapshot(sections, resolve=observable):
    for section in sections:
        metadata = section.get('row_meta', [])
        for index, row in enumerate(section['rows']):
            if not any(cell.strip() for cell in row):
                continue
            entry = {
                'indicator_id': metadata[index]['id'] if index < len(metadata) else None,
                'section_id': section['id'], 'section': section['title'],
                'type': row[0], 'value': row[1], 'description': row[2],
            }
            try:
                key = resolve(row)
            except ValueError:
                yield entry, None, {'state': 'invalid'}
                continue
            yield entry, key, None if key else {'state': 'unsupported'}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TrustConfigurationError(ValueError):
    pass


def build_opener(*, context=None):
    if context is None:
        context = trusted_tls_context()
    # urllib installs the standard environment-aware ProxyHandler by default.
    return urllib_opener(HTTPSHandler(context=context), NoRedirect)


def trusted_tls_context():
    bundle = next((os.environ[name] for name in (
        'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE', 'SSL_CERT_FILE'
    ) if os.environ.get(name)), None)
    try:
        if bundle:
            # Explicit trust bundles take precedence over the bundled defaults.
            trust = {'capath': bundle} if os.path.isdir(bundle) else {'cafile': bundle}
            context = ssl.create_default_context(**trust)
        else:
            context = ssl.create_default_context()
            context.load_verify_locations(cafile=certifi.where())
    except (OSError, ValueError):
        raise TrustConfigurationError() from None
    return context


def api_error_code(error):
    try:
        code = json.loads(error.read(16384))['error']['code']
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return code if isinstance(code, str) and code in KNOWN_API_ERRORS else None


def transport_message(error, proxied):
    reason = error.reason if isinstance(error, URLError) else error
    if isinstance(reason, ssl.SSLCertVerificationError):
        return 'VirusTotal SSL certificate verification failed.'
    if isinstance(reason, ssl.SSLError):
        return 'Could not establish a verified TLS connection to VirusTotal.'
    if isinstance(reason, TimeoutError):
        return 'The connection to VirusTotal timed out.'
    if proxied:
        return 'Could not connect to VirusTotal through the configured proxy.'
    return 'Could not establish a network connection to VirusTotal.'


def retry_delay(value):
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        try:
            return max(1, int((parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            return 60


def lookup(opener, api_key, key, *, timeout=15, operation='assessment', reference=None):
    collection, value = key
    url = f'{VT_ORIGIN}/api/v3/{collection}/{quote(value, safe="")}'
    started = time.monotonic()
    status = code = exception = None
    proxied = False
    try:
        if opener is None:
            host = urlsplit(VT_ORIGIN).hostname
            proxied = bool(getproxies().get('https')) and not proxy_bypass(host)
            opener = build_opener()
        with opener.open(Request(url, headers={'x-apikey': api_key}), timeout=timeout) as response:
            status = getattr(response, 'status', 200)
            limit = 4 * 1024 * 1024
            body = response.read(limit + 1)
            if len(body) > limit:
                raise ValueError('VirusTotal response exceeds the report size limit.')
            data = json.loads(body)['data']
        attrs = data['attributes']
        if not isinstance(attrs, dict):
            raise ValueError('Invalid report attributes.')
        if collection == 'files':
            identifier = data['id']
            if not is_hex(identifier, 64) or attrs.get('sha256', identifier) != identifier:
                raise ValueError('Invalid canonical file identifier.')
            aliases = {
                name: attrs[name] for name, length in HASH_LENGTHS.items()
                if is_hex(attrs.get(name), length)
            }
            aliases['sha256'] = identifier
            if value not in aliases.values():
                raise ValueError('File report does not match requested hash.')
            stats = attrs.get('last_analysis_stats', {})
            counts = [number for number in stats.values() if type(number) is int and number >= 0]
            malicious = stats.get('malicious', 0)
            downloadable = attrs.get('downloadable')
            return {
                'state': 'match', 'report': f'{VT_ORIGIN}/gui/file/{identifier}',
                'sha256': identifier, 'aliases': list(aliases.values()),
                'filename': str(attrs.get('meaningful_name') or '')[:4000],
                'file_type': str(attrs.get('type_description') or '')[:300],
                'size': attrs['size'] if type(attrs.get('size')) is int and attrs['size'] >= 0 else None,
                'detected': malicious if type(malicious) is int and malicious >= 0 else 0,
                'engines': sum(counts),
                'availability': {True: 'Available', False: 'Unavailable'}.get(
                    downloadable if type(downloadable) is bool else None, 'Unverified'),
            }, None
        if collection == 'urls':
            value = data['id']
            if not is_hex(value, 64):
                raise ValueError('Invalid URL report identifier.')
        report_kind = {'urls': 'url', 'domains': 'domain', 'ip_addresses': 'ip-address'}[collection]
        return {'state': 'match', 'report': f'{VT_ORIGIN}/gui/{report_kind}/{quote(value, safe=":")}'}, None
    except HTTPError as error:
        status = error.code
        with error:
            code = api_error_code(error)
            if status == 404:
                return {'state': 'not_found'}, None
            if status == 429:
                return {'state': 'error', 'message': 'VirusTotal API quota or rate limit exceeded.'}, retry_delay(
                    error.headers.get('Retry-After') if error.headers else None
                )
            messages = {
                401: 'VirusTotal rejected the configured API key.',
                403: 'Your VirusTotal account does not have permission to perform this operation.',
                407: 'Could not connect to VirusTotal through the configured proxy.',
            }
            message = messages.get(status)
            if not message:
                message = ('VirusTotal returned a service error.' if status >= 500
                           else f'VirusTotal returned an unexpected HTTP status ({status}).')
            return {'state': 'error', 'message': message}, None
    except TrustConfigurationError:
        exception = 'TrustConfigurationError'
        return {'state': 'error', 'message': 'VirusTotal certificate trust could not be configured. Check the CA bundle path.'}, None
    except OSError as error:
        reason = error.reason if isinstance(error, URLError) else error
        exception = type(reason).__name__
        return {'state': 'error', 'message': transport_message(error, proxied)}, None
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        exception = type(error).__name__
        message = 'VirusTotal returned an invalid report response.' if status else INTERNAL_ERROR
        return {'state': 'error', 'message': message}, None
    except Exception as error:
        exception = type(error).__name__
        return {'state': 'error', 'message': INTERNAL_ERROR}, None
    finally:
        logger = LOGGER.warning if exception or (status is not None and status >= 400 and status != 404) else LOGGER.info
        logger(
            'VirusTotal operation=%s method=GET endpoint=/api/v3/%s/{indicator} status=%s '
            'api_error=%s exception=%s elapsed_ms=%d timeout_s=%s reference=%s',
            operation, collection, status, code, exception, (time.monotonic() - started) * 1000,
            timeout, reference,
        )


def initialize(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS vt_assessments (
            id TEXT PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
            actor TEXT NOT NULL, status TEXT NOT NULL, started TEXT NOT NULL,
            updated REAL NOT NULL, eligible INTEGER NOT NULL, total INTEGER NOT NULL,
            message TEXT, initiator_uuid TEXT
        );
        CREATE INDEX IF NOT EXISTS vt_assessments_case ON vt_assessments(case_id, started);
        CREATE UNIQUE INDEX IF NOT EXISTS one_active_vt_assessment ON vt_assessments((1))
            WHERE status IN ('queued', 'running');
        CREATE TABLE IF NOT EXISTS vt_assessment_results (
            assessment_id TEXT NOT NULL REFERENCES vt_assessments(id) ON DELETE CASCADE,
            position INTEGER NOT NULL, result TEXT NOT NULL,
            PRIMARY KEY(assessment_id, position)
        );
        CREATE TABLE IF NOT EXISTS vt_indicator_reports (
            case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
            indicator_id TEXT NOT NULL, observable TEXT NOT NULL,
            report TEXT NOT NULL, assessed TEXT NOT NULL, actor TEXT NOT NULL,
            attempt TEXT,
            PRIMARY KEY(case_id, indicator_id, observable)
        );
        CREATE TABLE IF NOT EXISTS vt_user_request_schedule (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            next_request REAL NOT NULL
        );
    """)
    if 'initiator_uuid' not in {row[1] for row in connection.execute('PRAGMA table_info(vt_assessments)')}:
        connection.execute('ALTER TABLE vt_assessments ADD COLUMN initiator_uuid TEXT')
        connection.commit()
    if 'attempt' not in {row[1] for row in connection.execute('PRAGMA table_info(vt_indicator_reports)')}:
        connection.execute('ALTER TABLE vt_indicator_reports ADD COLUMN attempt TEXT')
        connection.commit()


def current_reports(connection, cid, entries):
    records = {
        (row['indicator_id'], row['observable']): row
        for row in connection.execute('SELECT * FROM vt_indicator_reports WHERE case_id=?', (cid,))
    }
    if not records:
        return
    for entry, key, _ in entries:
        if entry['indicator_id'] and key:
            record = records.get((entry['indicator_id'], json.dumps(key)))
            if record:
                yield entry, record


def export_reports(connection, cid, sections):
    records = []
    for _, record in current_reports(connection, cid, snapshot(sections, legacy_observable)):
        item = {field: record[field] for field in ('indicator_id', 'report', 'assessed', 'actor')}
        if record['attempt']:
            attempt = json.loads(record['attempt'])
            item['attempt'] = {key: attempt[key] for key in ('state', 'assessed', 'availability') if key in attempt}
        records.append(item)
    return records


def validate_reports(records, sections):
    if not isinstance(records, list) or len(records) > 10000:
        raise ValueError('Invalid VirusTotal report associations.')
    if not records:
        return []
    keys = {
        entry['indicator_id']: key for entry, key, _ in snapshot(sections, legacy_observable)
        if entry['indicator_id'] and key
    }
    validated = {}
    for record in records:
        if not isinstance(record, dict):
            raise ValueError('Invalid VirusTotal report association.')
        identifier, report, assessed, actor = (
            record.get(field) for field in ('indicator_id', 'report', 'assessed', 'actor')
        )
        if not isinstance(report, str) or not all(isinstance(value, str) and value for value in (identifier, assessed, actor)):
            raise ValueError('Invalid VirusTotal report association.')
        if identifier in validated or identifier not in keys or len(actor) > 200:
            raise ValueError('Invalid VirusTotal indicator identity or actor.')
        if len(assessed) > 40 or datetime.fromisoformat(assessed).utcoffset() is None:
            raise ValueError('Invalid VirusTotal assessment timestamp.')
        collection, value = keys[identifier]
        if collection == 'files':
            pattern = '/gui/file/[0-9a-f]{64}'
            if len(value) == 64:
                pattern = '/gui/file/' + value
        elif collection == 'urls':
            pattern = '/gui/url/[0-9a-f]{64}'
        else:
            kind = 'domain' if collection == 'domains' else 'ip-address'
            pattern = re.escape(f'/gui/{kind}/{quote(value, safe=":")}')
        attempt = record.get('attempt')
        if attempt is not None:
            if (collection != 'files' or not isinstance(attempt, dict) or
                    attempt.get('state') not in ('found', 'not_found', 'failed')):
                raise ValueError('Invalid VirusTotal assessment state.')
            stamp = attempt.get('assessed')
            if not isinstance(stamp, str) or len(stamp) > 40 or datetime.fromisoformat(stamp).utcoffset() is None:
                raise ValueError('Invalid VirusTotal assessment timestamp.')
            attempt = {field: attempt[field] for field in ('state', 'assessed')}
            availability = record['attempt'].get('availability')
            if availability in ('Available', 'Unavailable', 'Unverified'):
                attempt['availability'] = availability
        if report:
            if not re.fullmatch(re.escape(VT_ORIGIN) + pattern, report):
                raise ValueError('Invalid VirusTotal report URL.')
        elif not attempt or attempt['state'] == 'found':
            raise ValueError('Missing VirusTotal report URL.')
        validated[identifier] = (identifier, json.dumps(keys[identifier]), report, assessed, actor,
                                 json.dumps(attempt) if attempt else None)
    return list(validated.values())


def restore_reports(connection, cid, records):
    connection.executemany("""
        INSERT INTO vt_indicator_reports(case_id,indicator_id,observable,report,assessed,actor,attempt)
        VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(case_id, indicator_id, observable) DO UPDATE SET
            report=CASE WHEN excluded.report!='' AND (vt_indicator_reports.report='' OR
                julianday(excluded.assessed)>=julianday(vt_indicator_reports.assessed))
                THEN excluded.report ELSE vt_indicator_reports.report END,
            assessed=CASE WHEN excluded.report!='' AND (vt_indicator_reports.report='' OR
                julianday(excluded.assessed)>=julianday(vt_indicator_reports.assessed))
                THEN excluded.assessed ELSE vt_indicator_reports.assessed END,
            actor=excluded.actor, attempt=excluded.attempt
        WHERE julianday(COALESCE(json_extract(excluded.attempt,'$.assessed'), excluded.assessed)) >=
              julianday(COALESCE(json_extract(vt_indicator_reports.attempt,'$.assessed'), vt_indicator_reports.assessed))
    """, ((cid, *record) for record in records))


def record_attempt(connection, cid, entry, key, result, stamp, actor):
    if not key or not entry['indicator_id']:
        return
    report = result.get('report', '')
    attempt = {'state': {'match': 'found', 'not_found': 'not_found', 'error': 'failed'}[result['state']],
               'assessed': stamp}
    if result.get('message'):
        attempt['message'] = result['message']
    if 'availability' in result:
        attempt['availability'] = result['availability']
    else:
        previous = connection.execute(
            "SELECT json_extract(attempt, '$.availability') FROM vt_indicator_reports "
            "WHERE case_id=? AND indicator_id=? AND observable=?",
            (cid, entry['indicator_id'], json.dumps(key)),
        ).fetchone()
        if previous and previous[0]:
            attempt['availability'] = previous[0]
    restore_reports(connection, cid, [(entry['indicator_id'], json.dumps(key), report,
                                      stamp, actor, json.dumps(attempt))])


def register_vt_assessment(app, db, case, now):
    with app.app_context():
        initialize(db())

    def audit(actor, action):
        db().execute('INSERT INTO audit(actor,action,created) VALUES(?,?,?)', (actor, action, now()))

    def check_read():
        if not all(has_permission(g.user, permission, db()) for permission in ('cases:read', 'indicators:read')):
            abort(403)

    def restriction(case_row, user):
        if not user or user['forced'] or not all(
            has_permission(user, permission, db()) for permission in
            ('cases:read', 'indicators:read', 'cases:update', 'indicators:write')
        ):
            return 'You do not have permission to assess indicators.'
        if case_row['stage'] not in (1, 2) or (case_row['owner_required'] and not case_row['owner_active']):
            return 'Start or reopen analysis and satisfy the case ownership requirements.'
        if not enabled(db(), user['id']):
            return 'Enable VirusTotal Assessment in User Settings → Features.'
        return None

    def interval_seconds():
        try:
            return max(1, min(60, int(os.environ.get('MWS_VT_REQUEST_INTERVAL', '16'))))
        except ValueError:
            return 16

    def request_wait(uid):
        schedule = db().execute('SELECT next_request FROM vt_user_request_schedule WHERE user_id=?', (uid,)).fetchone()
        return schedule[0] - time.time() if schedule else 0

    def reserve_request(uid, delay):
        db().execute('INSERT OR REPLACE INTO vt_user_request_schedule VALUES(?,?)', (uid, time.time() + delay))

    def integrations(cid, entries, job, rows):
        records = {entry['indicator_id']: record for entry, record in current_reports(db(), cid, entries)}
        active = job and job['status'] in ACTIVE and job['updated'] >= time.time() - 120
        queued = {(row['indicator_id'], row.get('lookup_hash')) for row in rows if row['state'] == 'pending'}
        payload = {}
        for entry, key, result in entries:
            identifier = entry['indicator_id']
            if not identifier or (not key and result['state'] != 'invalid'):
                continue
            record = records.get(identifier)
            data = {'type': entry['type'], 'value': entry['value'], 'url': (record['report'] or None) if record else None,
                    'status': 'invalid' if not key else 'not_assessed'}
            if record:
                attempt = json.loads(record['attempt']) if record['attempt'] else {'state': 'found', 'assessed': record['assessed']}
                data.update(status=attempt['state'], assessed=attempt['assessed'], message=attempt.get('message'),
                            availability=attempt.get('availability'))
                if data['url']:
                    data['sha256'] = data['url'].rsplit('/', 1)[-1]
            if key:
                data['lookup_hash'] = key[1]
                data['hash_type'] = file_hash_algorithm(canonical_type(entry['type']))
                if (identifier, key[1]) in queued:
                    data['status'] = 'pending' if active else 'failed'
                    if not active:
                        data['message'] = job['message'] or 'Assessment interrupted.'
            payload[identifier] = data
        return payload

    def job_rows(job):
        if job is None:
            return []
        rows = []
        for record in db().execute(
            'SELECT result FROM vt_assessment_results WHERE assessment_id=? ORDER BY position', (job['id'],)
        ):
            row = json.loads(record[0])
            if 'lookup_hash' not in row:
                # Historical jobs may contain network indicators and predate the normalized hash field.
                try:
                    key = observable((row['type'], row['value']))
                except ValueError:
                    row['state'] = 'invalid'
                else:
                    if key:
                        row['lookup_hash'] = key[1]
                    else:
                        row['state'] = 'unsupported'
            rows.append(row)
        return rows

    def persist_incomplete(job, reason):
        for row in job_rows(job):
            if row['state'] == 'pending' and row.get('lookup_hash'):
                record_attempt(db(), job['case_id'], row, ('files', row['lookup_hash']),
                               {'state': 'error', 'message': reason}, now(), job['actor'])

    def reports(cid):
        check_read()
        case(cid)
        job = latest(cid)
        return {'integrations': integrations(cid, list(snapshot(load_table(db, cid)['sections'])), job, job_rows(job))}, 200, {
            'Cache-Control': 'no-store'
        }

    @app.post('/account/features/virustotal/test')
    def test_vt_connection():
        uid = g.user['id']
        directory = app.extensions['backup_workspace'].directory
        fd = os.open(directory / f'vt-connection-{uid}.lock', os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                flash('A VirusTotal connection test is already in progress.')
            else:
                run_connection_test(uid, g.user['user_uuid'])
        finally:
            os.close(fd)
        return redirect(url_for('account_features'), 303)

    def run_connection_test(uid, identity):
        api_key = None
        with db():
            db().execute('BEGIN IMMEDIATE')
            if not enabled(db(), uid):
                abort(403)
            if request_wait(uid) > 0:
                flash('Wait for your VirusTotal request cooldown before testing again.')
            else:
                try:
                    api_key = credential(db(), g.user)
                except CredentialError as error:
                    flash(str(error))
                else:
                    interval = interval_seconds()
                    reserve_request(uid, interval)
        if api_key is not None:
            reference = uuid.uuid4().hex
            LOGGER.info('VirusTotal connection test initiated reference=%s', reference)
            result, cooldown = lookup(None, api_key, ('domains', 'example.com'), timeout=5,
                                      operation='connection_test', reference=reference)
            if cooldown is not None:
                with db():
                    db().execute('BEGIN IMMEDIATE')
                    if db().execute('SELECT 1 FROM users WHERE id=? AND user_uuid=?', (uid, identity)).fetchone():
                        reserve_request(uid, max(interval, cooldown))
            flash(NOT_FOUND if result['state'] == 'not_found' else result.get('message') or
                  'VirusTotal accepted the API key for a report lookup. Sample download permissions were not tested.')

    def latest(cid):
        return db().execute(
            'SELECT * FROM vt_assessments WHERE case_id=? ORDER BY rowid DESC LIMIT 1', (cid,)
        ).fetchone()

    def expire():
        jobs = db().execute("""
            SELECT id, case_id, actor FROM vt_assessments
            WHERE status IN ('queued', 'running') AND updated<?
        """, (time.time() - 120,)).fetchall()
        for job in jobs:
            reason = 'Assessment interrupted. Start a new assessment.'
            db().execute("UPDATE vt_assessments SET status='failed', message=? WHERE id=?", (reason, job['id']))
            persist_incomplete(job, reason)
            audit(job['actor'], f'VirusTotal assessment interrupted for case {job["case_id"]} (job {job["id"]})')

    def status(cid):
        check_read()
        if not enabled(db(), g.user['id']):
            return {'error': 'Enable VirusTotal Assessment in User Settings → Features.'}, 403, {'Cache-Control': 'no-store'}
        current = case(cid)
        entries = list(snapshot(load_table(db, cid)['sections']))
        eligible = sum(key is not None for _, key, _ in entries)
        job = latest(cid)
        reason = restriction(current, g.user)
        if not reason:
            try:
                credential(db(), g.user)
            except CredentialError as error:
                reason = str(error)
        if not eligible:
            reason = reason or NO_HASHES
        rows = job_rows(job)
        payload = {
            'eligible': eligible, 'disabled_reason': reason, 'assessment': None,
            'integrations': integrations(cid, entries, job, rows),
        }
        if job:
            counts = Counter(row['state'] for row in rows)
            unique = {row['lookup_hash']: row for row in rows if row.get('lookup_hash') and row.get('attempted')}
            unique_counts = Counter(row['state'] for row in unique.values())
            errors = Counter(row['message'] for row in rows if row['state'] == 'error')
            samples = {}
            for row in rows:
                if row.get('sha256'):
                    sample = samples.setdefault(row['sha256'], {'file': row, 'indicators': []})
                    sample['indicators'].append({field: row[field] for field in (
                        'indicator_id', 'type', 'value', 'description', 'section_id', 'section'
                    )})
            interrupted = job['status'] in ACTIVE and job['updated'] < time.time() - 120
            payload['assessment'] = {
                'id': job['id'], 'status': 'failed' if interrupted else job['status'], 'started': job['started'],
                'total': job['total'], 'processed': len(rows) - counts['pending'], 'matches': counts['match'],
                'not_found': counts['not_found'], 'unsupported': counts['unsupported'],
                'errors': counts['error'], 'invalid': counts['invalid'], 'eligible': job['eligible'],
                'unique_assessed': len(unique), 'unique_found': unique_counts['match'],
                'unique_not_found': unique_counts['not_found'], 'unique_failed': unique_counts['error'],
                'error_details': [{'message': message, 'count': count} for message, count in errors.items()],
                'downloadable': sum(
                    sample['file']['availability'] == 'Available' for sample in samples.values()
                ), 'unverified': sum(
                    sample['file']['availability'] == 'Unverified' for sample in samples.values()
                ), 'assessed': counts['match'] + counts['not_found'] + sum(
                    row['state'] == 'error' and row.get('attempted', False) for row in rows
                ), 'samples': list(samples.values()),
                'message': 'Assessment interrupted. Start a new assessment.' if interrupted else job['message'],
            }
        return payload, 200, {'Cache-Control': 'no-store'}

    @contextmanager
    def worker_context():
        from backup_workspace import lock

        backup = app.extensions['backup_workspace']
        with lock(backup.maintenance, False), lock(backup.writes, False), app.app_context():
            yield

    def worker(job_id, cid, uid, identity, actor, entries):
        def finish(state, message=None):
            with worker_context(), db():
                changed = db().execute("""
                    UPDATE vt_assessments SET status=?, updated=?, message=?
                    WHERE id=? AND status IN ('queued', 'running')
                """, (state, time.time(), message, job_id)).rowcount
                if changed:
                    if state == 'failed':
                        persist_incomplete(latest(cid), message)
                    audit(actor, f'VirusTotal assessment {state} for case {cid} (job {job_id})')

        def lookup_with_quota(key, interval):
            while True:
                with worker_context():
                    wait = request_wait(uid)
                    if wait > 60:
                        return None, 'VirusTotal requested a longer cooldown. Try again later.'
                    if wait <= 0:
                        with db():
                            db().execute('BEGIN IMMEDIATE')
                            active = db().execute(
                                "UPDATE vt_assessments SET updated=? WHERE id=? AND status='running'",
                                (time.time(), job_id),
                            ).rowcount
                            if not active:
                                return None, None
                            current = case(cid)
                            user = db().execute('SELECT * FROM users WHERE id=? AND user_uuid=? AND active=1',
                                                (uid, identity)).fetchone()
                            reason = restriction(current, user)
                            if reason:
                                return None, reason
                            wait = request_wait(uid)
                            if wait > 0:
                                continue
                            try:
                                api_key = credential(db(), user)
                            except CredentialError as error:
                                return None, str(error)
                            reserve_request(uid, interval)
                        result, cooldown = lookup(None, api_key, key, reference=job_id)
                        result['attempted'] = True
                        if cooldown is not None:
                            with db():
                                if db().execute('SELECT 1 FROM users WHERE id=? AND user_uuid=?', (uid, identity)).fetchone():
                                    reserve_request(uid, max(interval, cooldown))
                        return result, None
                time.sleep(wait)

        try:
            with worker_context(), db():
                claimed = db().execute(
                    "UPDATE vt_assessments SET status='running', updated=? WHERE id=? AND status='queued'",
                    (time.time(), job_id),
                ).rowcount
            if not claimed:
                return
            cache = {}
            interval = interval_seconds()
            for position, (entry, key, result) in enumerate(entries):
                if key and key not in cache:
                    result, reason = lookup_with_quota(key, interval)
                    if result is None:
                        if reason:
                            finish('failed', reason)
                        return
                    cache[key] = result
                    for alias in result.pop('aliases', []):
                        cache[('files', alias)] = result
                elif key:
                    result = cache[key]

                with worker_context(), db():
                    changed = db().execute(
                        "UPDATE vt_assessments SET updated=? WHERE id=? AND status='running'",
                        (time.time(), job_id),
                    ).rowcount
                    if not changed:
                        return
                    db().execute('UPDATE vt_assessment_results SET result=? WHERE assessment_id=? AND position=?',
                                 (json.dumps({**entry, **result, 'lookup_hash': key[1] if key else None}), job_id, position))
                    record_attempt(db(), cid, entry, key, result, now(), actor)
                    if entry['indicator_id'] and result.get('report'):
                        audit(actor, f'VirusTotal report associated with indicator {entry["indicator_id"]} in case {cid}')
            finish('completed')
        except Exception as error:
            LOGGER.error('VirusTotal assessment failed reference=%s exception=%s', job_id, type(error).__name__)
            finish('failed', INTERNAL_ERROR)

    def start(cid):
        check_read()
        current = case(cid)
        reason = restriction(current, g.user)
        if reason:
            return {'error': reason}, 403
        try:
            credential(db(), g.user)
        except CredentialError as error:
            return {'error': str(error)}, 403
        entries = list(snapshot(load_table(db, cid)['sections']))
        eligible = sum(key is not None for _, key, _ in entries)
        if not eligible:
            return {'error': NO_HASHES}, 409
        actor, uid = g.user['username'], g.user['id']
        job_id = uuid.uuid4().hex
        with db():
            db().execute('BEGIN IMMEDIATE')
            expire()
            active = db().execute(
                "SELECT id, case_id, initiator_uuid FROM vt_assessments WHERE status IN ('queued', 'running')"
            ).fetchone()
            if active:
                if active['case_id'] == cid and active['initiator_uuid'] == g.user['user_uuid']:
                    return {'id': active['id'], 'status': 'running'}, 202
                return {'error': 'A VirusTotal assessment is already running. Try again when it finishes.'}, 409
            db().execute('DELETE FROM vt_assessments WHERE case_id=?', (cid,))
            db().execute('INSERT INTO vt_assessments VALUES(?,?,?,?,?,?,?,?,NULL,?)',
                         (job_id, cid, actor, 'queued', now(), time.time(), eligible, len(entries),
                          g.user['user_uuid']))
            db().executemany('INSERT INTO vt_assessment_results VALUES(?,?,?)', (
                (job_id, position, json.dumps({**entry, **(result or {'state': 'pending'}),
                                                   'lookup_hash': key[1] if key else None}))
                for position, (entry, key, result) in enumerate(entries)
            ))
            audit(actor, f'VirusTotal assessment started for case {cid} (job {job_id})')
        try:
            threading.Thread(target=worker, args=(job_id, cid, uid, g.user['user_uuid'], actor, entries), daemon=True).start()
        except RuntimeError:
            with db():
                db().execute("UPDATE vt_assessments SET status='failed', message=? WHERE id=?",
                             ('Could not start the assessment worker.', job_id))
                persist_incomplete(latest(cid), 'Could not start the assessment worker.')
                audit(actor, f'VirusTotal assessment failed to start for case {cid} (job {job_id})')
            return {'error': 'Could not start the assessment worker.'}, 503
        return {'id': job_id, 'status': 'queued'}, 202

    app.add_url_rule('/cases/<int:cid>/indicators/vt-reports', 'vt_report_links', reports)
    app.add_url_rule('/cases/<int:cid>/indicators/vt-assessment', 'vt_assessment_status', status)
    app.add_url_rule('/cases/<int:cid>/indicators/vt-assessment', 'vt_assessment_start', start, methods=['POST'])
    return status, start
