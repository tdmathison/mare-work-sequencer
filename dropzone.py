"""Personal DropZone preferences and an authenticated, read-only connection check."""
import fcntl
import ipaddress
import json
import logging
import os
import re
import sqlite3
import ssl
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request

from flask import abort, flash, g, redirect, request, url_for

from integration_http import TrustConfigurationError, build_local_http_opener, build_opener
from settings_navigation import saved_destination
from user_features import CredentialError, enabled, master_key, seal, unseal

FEATURE = 'dropzone'
DEFAULT_PASSWORD = 'infected'
LOGGER = logging.getLogger('app.dropzone')


def normalize_destination(value, *, allow_local_http=None):
    value = value.strip()
    if value and '://' not in value:
        raise ValueError('Include a URL scheme in the DropZone address, such as https://.')
    if (not value or len(value) > 500 or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
            or any(c in value for c in '%\\?#')):
        raise ValueError('Enter a valid DropZone base URL without queries, fragments, or escaped paths.')
    try:
        parsed = urlsplit(value)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        raise ValueError('Enter a valid DropZone host and port.') from None
    if parsed.username is not None:
        raise ValueError('Remove embedded credentials from the DropZone address.')
    if (parsed.scheme not in ('https', 'http') or not host or port == 0 or
            not re.fullmatch(r'(?:\[[0-9a-fA-F:.]+\]|[^:@\[\]]+)(?::[0-9]+)?', parsed.netloc)):
        raise ValueError('Enter a valid HTTP or HTTPS DropZone base URL.')
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
        if len(host) > 253 or any(
            not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
            for label in host.split('.')
        ):
            raise ValueError('Enter a valid DropZone host.') from None

    if parsed.scheme == 'http':
        if allow_local_http is None:
            setting = os.environ.get('MWS_DROPZONE_ALLOW_LOCAL_HTTP', '').strip().lower()
            allow_local_http = setting in ('true', '1', 'yes', 'on')
        if not allow_local_http:
            raise ValueError('HTTP is disabled for DropZone. Use HTTPS or ask your administrator to set MWS_DROPZONE_ALLOW_LOCAL_HTTP=true for local development.')
        if host != 'localhost' and (address is None or not address.is_loopback):
            raise ValueError('DropZone HTTP is permitted only for loopback addresses. Use HTTPS for remote destinations.')

    if address is not None:
        host = f'[{address}]' if address.version == 6 else str(address)
    path = parsed.path.rstrip('/')
    if path and any(segment in ('', '.', '..') or not re.fullmatch(r'[a-zA-Z0-9._~-]+', segment)
                    for segment in path[1:].split('/')):
        raise ValueError('Enter a DropZone base path without empty or traversal segments.')
    default_port = 443 if parsed.scheme == 'https' else 80
    authority = host if port in (None, default_port) else f'{host}:{port}'
    return f'{parsed.scheme}://{authority}{path}'


def approved_destination(value):
    destination = normalize_destination(value)
    configured = os.environ.get('MWS_DROPZONE_APPROVED_URLS', '')
    if not configured.strip():
        raise ValueError('No DropZone destinations are approved. Ask your administrator to set MWS_DROPZONE_APPROVED_URLS.')
    try:
        # Canonicalize saved loopback entries even when HTTP is switched off; the requested URL was checked above.
        approved = {normalize_destination(item, allow_local_http=True)
                    for item in configured.split(',') if item.strip()}
    except ValueError:
        raise ValueError('The administrator’s DropZone destination list is invalid.') from None
    if destination not in approved:
        raise ValueError('This DropZone address is not approved by the administrator.')
    return destination


def saved_address(connection, uid):
    row = connection.execute('SELECT address FROM dropzone_user_settings WHERE user_id=?', (uid,)).fetchone()
    return row['address'] if row else ''


def credential_bundle(connection, user):
    row = connection.execute(
        'SELECT ciphertext FROM user_feature_credentials WHERE user_id=? AND feature_key=?',
        (user['id'], FEATURE),
    ).fetchone()
    if not row:
        return {'token': '', 'password': DEFAULT_PASSWORD}
    try:
        return json.loads(unseal(master_key(), user['user_uuid'], FEATURE, row['ciphertext']))
    except (CredentialError, ValueError):
        raise CredentialError('DropZone credentials could not be decrypted. Check the master encryption key.') from None


def public_settings(connection, user):
    active = enabled(connection, user['id'], FEATURE)
    address = saved_address(connection, user['id'])
    error = None
    bundle = None
    stored = connection.execute(
        'SELECT 1 FROM user_feature_credentials WHERE user_id=? AND feature_key=?',
        (user['id'], FEATURE),
    ).fetchone() is not None
    try:
        master_key()
        bundle = credential_bundle(connection, user)
    except CredentialError as exc:
        error = str(exc)
    configured = bool(bundle and bundle['token'])
    password_configured = bool(stored and bundle and bundle['password'])
    complete = bool(address and configured and password_configured)
    if active and not error and address:
        try:
            approved_destination(address)
        except ValueError as exc:
            error = str(exc)
    return {'enabled': active, 'address': address, 'configured': configured,
            'archive_password_configured': password_configured, 'configuration_complete': complete,
            'error': error, 'ready': active and complete and error is None}


def submission_readiness(connection, user, case, can_edit):
    if not enabled(connection, user['id'], FEATURE):
        return {'enabled': False}
    settings = public_settings(connection, user)
    reason = settings['error']
    if not reason and not settings['configuration_complete']:
        reason = 'Save an approved DropZone address, archive password, and API token in Settings → Features.'
    if not reason and (case['workspace_locked'] or not can_edit):
        reason = 'You need permission to edit indicators in an active case.'
    if reason:
        LOGGER.info('DropZone submission unavailable for current case')
    return {
        'enabled': True, 'reason': reason, 'address': settings['address'],
        'transfer_notice': 'Sample transfers require an authorized DropZone transfer provider. File review is available.',
    }


def probe(address, token):
    """Check scope using DropZone's documented list route. Discard the response body."""
    try:
        address = approved_destination(address)
    except ValueError as exc:
        return 422, str(exc)
    try:
        target = urlsplit(address + '/api/v1/files?limit=1')
        headers = {'Authorization': f'Bearer {token}'}
        if target.scheme == 'http':
            # Pin localhost to a literal address and bypass environment proxies.
            if target.hostname == 'localhost':
                headers['Host'] = target.netloc
                authority = '127.0.0.1' if target.port is None else f'127.0.0.1:{target.port}'
                target = target._replace(netloc=authority)
            opener = build_local_http_opener()
        else:
            opener = build_opener()
        req = Request(urlunsplit(target), headers=headers)
        with opener.open(req, timeout=5) as response:
            if response.status == 200 and response.headers.get_content_type() == 'application/json':
                return 200, 'DropZone connection verified with files:read access.'
            return 502, 'DropZone returned an unexpected response.'
    except TrustConfigurationError:
        return 503, 'DropZone certificate trust is misconfigured. Check the CA bundle.'
    except HTTPError as exc:
        with exc:
            if exc.code == 401:
                return 401, 'DropZone rejected the API token.'
            if exc.code == 403:
                return 403, 'The DropZone token requires files:read access.'
            if 300 <= exc.code < 400:
                return 502, 'DropZone returned a redirect. Verify the approved base address.'
            return 502, f'DropZone returned HTTP {exc.code}. Check the approved base address and service.'
    except OSError as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        if isinstance(reason, ssl.SSLError):
            return 502, 'DropZone TLS verification failed. Check the trusted CA bundle.'
        if isinstance(reason, TimeoutError):
            return 504, 'The DropZone connection timed out.'
        return 502, 'Could not connect to DropZone. Check network and proxy settings.'


def register_dropzone(app, db, now, audit):
    with app.app_context(), db() as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS dropzone_user_settings (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                address TEXT NOT NULL
            )
        """)

    @app.post('/account/features/dropzone')
    def save_dropzone_feature():
        values = request.form.getlist('enabled')
        if not values or values[-1] not in ('0', '1'):
            abort(400)
        stamp = now()
        db().execute("""
            INSERT INTO user_feature_settings VALUES(?,?,?,?,?)
            ON CONFLICT(user_id, feature_key) DO UPDATE SET enabled=excluded.enabled, updated_at=excluded.updated_at
        """, (g.user['id'], FEATURE, int(values[-1]), stamp, stamp))
        audit('Enabled own DropZone feature' if values[-1] == '1' else 'Disabled own DropZone feature')
        flash('DropZone feature preference saved.')
        return redirect(saved_destination(url_for('account_features')), 303)

    @app.post('/account/features/dropzone/settings')
    def save_dropzone_settings():
        uid = g.user['id']
        if not enabled(db(), uid, FEATURE):
            abort(403)
        operation = request.form.get('operation')
        if operation not in ('save', 'remove_token'):
            abort(400)
        try:
            with db() as connection:
                connection.execute('BEGIN IMMEDIATE')
                existing = credential_bundle(db(), g.user)
                if operation == 'remove_token':
                    existing['token'] = ''
                else:
                    raw_address = request.form.get('address', '').strip()
                    address = approved_destination(raw_address) if raw_address else ''
                    token = request.form.get('api_token', '').strip()
                    password = request.form.get('archive_password', '')
                    if token and not re.fullmatch(r'[!-~]{1,512}', token):
                        raise ValueError('Enter a DropZone API token without spaces or control characters.')
                    if len(password) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in password):
                        raise ValueError('Enter an archive password of at most 128 characters without control characters.')
                    if existing['token'] and address != saved_address(db(), uid) and not token:
                        raise ValueError('Replace or remove the saved token before changing the DropZone address.')
                    if token and not address:
                        raise ValueError('Enter an approved DropZone address before saving an API token.')
                    if token:
                        existing['token'] = token
                    if password:
                        existing['password'] = password
                encrypted = seal(master_key(), g.user['user_uuid'], FEATURE, json.dumps(existing))
                if operation == 'save':
                    db().execute('INSERT OR REPLACE INTO dropzone_user_settings VALUES(?,?)', (uid, address))
                db().execute("""
                    INSERT INTO user_feature_credentials VALUES(?,?,?,?)
                    ON CONFLICT(user_id, feature_key) DO UPDATE SET ciphertext=excluded.ciphertext, updated_at=excluded.updated_at
                """, (uid, FEATURE, encrypted, now()))
                audit('Updated own DropZone configuration' if operation == 'save' else 'Removed own DropZone API token')
        except (CredentialError, ValueError) as exc:
            LOGGER.warning('DropZone settings rejected error=%s', type(exc).__name__)
            flash(str(exc))
            return redirect(url_for('account_features'), 303)
        except sqlite3.Error as exc:
            LOGGER.error('DropZone settings transaction failed error=%s', type(exc).__name__)
            flash('DropZone settings could not be saved. Try again or contact your administrator.')
            return redirect(url_for('account_features'), 303)
        flash('DropZone configuration saved.' if operation == 'save' else 'DropZone API token removed.')
        return redirect(saved_destination(url_for('account_features')), 303)

    def run_connection_test(uid):
        address = saved_address(db(), uid)
        if not address:
            return 422, 'Save an approved DropZone server address in Settings → Features.'
        try:
            token = credential_bundle(db(), g.user)['token']
            if not token:
                return 422, 'Save your DropZone API token first.'
        except (CredentialError, ValueError) as exc:
            return 422, str(exc)
        return probe(address, token)

    @app.post('/account/features/dropzone/test')
    def test_dropzone_connection():
        uid = g.user['id']
        if not enabled(db(), uid, FEATURE):
            abort(403)
        directory = app.extensions['backup_workspace'].directory
        try:
            fd = os.open(directory / f'dz-connection-{uid}.lock', os.O_CREAT | os.O_RDWR, 0o600)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    status, message = 409, 'A DropZone connection test is already in progress.'
                else:
                    status, message = run_connection_test(uid)
                    audit('Tested own DropZone connection')
            finally:
                os.close(fd)
        except Exception as exc:
            LOGGER.error('DropZone connection test failed error=%s', type(exc).__name__)
            status, message = 500, 'DropZone connection test could not finish. Try again or contact your administrator.'
        if request.accept_mimetypes.best == 'application/json':
            return {'message': message, 'ok': status == 200}, status, {'Cache-Control': 'no-store'}
        flash(message)
        return redirect(url_for('account_features'), 303)
