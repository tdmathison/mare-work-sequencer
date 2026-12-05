"""Private feature preferences and account-bound integration credentials."""
import base64
import logging
import os
import re
import sqlite3

from Cryptodome.Cipher import AES
from Cryptodome.Random import get_random_bytes
from flask import abort, current_app, flash, g, make_response, redirect, render_template, request, url_for
import click

from settings_navigation import saved_destination

VT_ASSESSMENT = 'virustotal_assessment'
MASTER_KEY = 'MWS_CREDENTIAL_ENCRYPTION_KEY'
CONFIG_ERROR = 'Credential encryption is unavailable. Ask your MWS administrator to configure ' + MASTER_KEY + '.'
DECRYPT_ERROR = 'The saved VirusTotal API key could not be decrypted. Contact your administrator or replace the key.'


class CredentialError(ValueError):
    pass


def initialize(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS user_feature_settings (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            feature_key TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            PRIMARY KEY(user_id, feature_key)
        );
        CREATE TABLE IF NOT EXISTS user_feature_credentials (
            user_id INTEGER NOT NULL, feature_key TEXT NOT NULL, ciphertext BLOB NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(user_id, feature_key),
            FOREIGN KEY(user_id, feature_key) REFERENCES user_feature_settings(user_id, feature_key)
                ON DELETE CASCADE
        );
    """)


def decode_master_key(value):
    """Accept the two canonical encodings of a 32-byte AES key."""
    if isinstance(value, str):
        if re.fullmatch(r'[0-9a-fA-F]{64}', value):
            return bytes.fromhex(value)
        if re.fullmatch(r'[A-Za-z0-9_-]{43}=', value):
            raw = base64.urlsafe_b64decode(value)
            if base64.urlsafe_b64encode(raw).decode('ascii') == value:
                return raw
    raise CredentialError(CONFIG_ERROR)


def master_key():
    return decode_master_key(current_app.config.get(MASTER_KEY))


def log_encryption_startup(app):
    logger = app.logger.getChild('credentials')
    logger.setLevel(logging.INFO)
    if not app.config.get(MASTER_KEY):
        logger.warning('Credential encryption configuration absent. Service unavailable. Set %s.', MASTER_KEY)
        return
    try:
        decode_master_key(app.config[MASTER_KEY])
    except CredentialError:
        logger.warning('Credential encryption configuration detected but invalid. Service unavailable. Expected a 32-byte key encoded as hex or padded URL-safe base64.')
    else:
        logger.info('Credential encryption configuration detected and valid. AES-256-GCM service initialized.')


def cipher(key, identity, feature, nonce=None):
    instance = AES.new(key, AES.MODE_GCM, nonce=nonce if nonce is not None else get_random_bytes(16))
    instance.update(f'mws-user-feature-v1:{identity}:{feature}'.encode())
    return instance


def seal(key, identity, feature, secret):
    instance = cipher(key, identity, feature)
    encrypted, tag = instance.encrypt_and_digest(secret.encode())
    return b'\x01' + instance.nonce + tag + encrypted


def unseal(key, identity, feature, value):
    if not isinstance(value, bytes) or len(value) <= 33 or value[0] != 1:
        raise CredentialError(DECRYPT_ERROR)
    try:
        instance = cipher(key, identity, feature, value[1:17])
        return instance.decrypt_and_verify(value[33:], value[17:33]).decode()
    except ValueError:
        raise CredentialError(DECRYPT_ERROR) from None


def enabled(connection, uid, feature=VT_ASSESSMENT):
    row = connection.execute(
        'SELECT enabled FROM user_feature_settings WHERE user_id=? AND feature_key=?', (uid, feature)
    ).fetchone()
    return bool(row and row['enabled'])


def credential(connection, user, feature=VT_ASSESSMENT):
    row = connection.execute(
        'SELECT ciphertext FROM user_feature_credentials WHERE user_id=? AND feature_key=?',
        (user['id'], feature),
    ).fetchone()
    if row is None:
        raise CredentialError('Save your personal VirusTotal API key in User Settings → Features.')
    return unseal(master_key(), user['user_uuid'], feature, row['ciphertext'])


def public_settings(connection, user):
    active = enabled(connection, user['id'])
    configured = connection.execute(
        'SELECT 1 FROM user_feature_credentials WHERE user_id=? AND feature_key=?',
        (user['id'], VT_ASSESSMENT),
    ).fetchone() is not None
    try:
        master_key()
        storage_error = None
    except CredentialError as error:
        storage_error = str(error)
    return {'enabled': active, 'configured': configured, 'storage_error': storage_error}


def render_account_features(connection, *, dropzone_draft=None, dropzone_error=None, status=200):
    from dropzone import settings as dropzone_settings

    dz_feature = dropzone_settings(connection, g.user)
    response = make_response(render_template(
        'user_features.html', vt_feature=public_settings(connection, g.user),
        dz_feature=dz_feature, dz_draft=dropzone_draft or dz_feature, dz_error=dropzone_error,
        dz_allow_http=current_app.config['MWS_DROPZONE_ALLOW_HTTP'],
        dz_verify_tls=current_app.config['MWS_DROPZONE_VERIFY_TLS'],
    ), status)
    response.headers['Cache-Control'] = 'no-store'
    return response


def register_user_features(app, db, now, audit):
    with app.app_context():
        initialize(db())
    log_encryption_startup(app)

    @app.get('/settings/features')
    def account_features():
        return render_account_features(db())

    @app.post('/account/features/virustotal')
    def save_vt_feature():
        values = request.form.getlist('enabled')
        value = values[-1] if values else None
        if value not in ('0', '1'):
            abort(400)
        stamp = now()
        db().execute("""
            INSERT INTO user_feature_settings VALUES(?,?,?,?,?)
            ON CONFLICT(user_id, feature_key) DO UPDATE SET enabled=excluded.enabled, updated_at=excluded.updated_at
        """, (g.user['id'], VT_ASSESSMENT, int(value), stamp, stamp))
        audit('Updated own VirusTotal Assessment preference')
        flash('VirusTotal Assessment preference saved.')
        return redirect(saved_destination(url_for('account_features')), 303)

    @app.post('/account/features/virustotal/credential')
    def save_vt_credential():
        uid = g.user['id']
        operation = request.form.get('operation')
        saved = True
        if operation == 'remove':
            db().execute('DELETE FROM user_feature_credentials WHERE user_id=? AND feature_key=?',
                         (uid, VT_ASSESSMENT))
            audit('Removed own VirusTotal credential')
            flash('VirusTotal API key removed.')
        elif operation == 'save':
            if not enabled(db(), uid):
                abort(403)
            secret = request.form.get('api_key', '').strip()
            if secret:
                if not re.fullmatch(r'[!-~]{1,512}', secret):
                    saved = False
                    flash('Enter a VirusTotal API key without spaces or control characters.')
                else:
                    try:
                        value = seal(master_key(), g.user['user_uuid'], VT_ASSESSMENT, secret)
                    except CredentialError as error:
                        saved = False
                        flash(str(error))
                    else:
                        db().execute("""
                            INSERT INTO user_feature_credentials VALUES(?,?,?,?)
                            ON CONFLICT(user_id, feature_key) DO UPDATE
                            SET ciphertext=excluded.ciphertext, updated_at=excluded.updated_at
                        """, (uid, VT_ASSESSMENT, value, now()))
                        audit('Saved own VirusTotal credential')
                        flash('VirusTotal API key saved.')
        else:
            abort(400)
        destination = url_for('account_features')
        return redirect(saved_destination(destination) if saved else destination, 303)

    @app.cli.command('rotate-credential-key')
    def rotate_credential_key():
        """Re-encrypt stored credentials while MWS workers are stopped."""
        try:
            previous = master_key()
            replacement = decode_master_key(os.environ.get('MWS_NEW_CREDENTIAL_ENCRYPTION_KEY'))
            if previous == replacement:
                raise CredentialError('Set a different MWS_NEW_CREDENTIAL_ENCRYPTION_KEY.')
            with db() as connection:
                connection.execute('BEGIN IMMEDIATE')
                rows = connection.execute("""
                    SELECT c.*, u.user_uuid FROM user_feature_credentials c JOIN users u ON u.id=c.user_id
                """).fetchall()
                for row in rows:
                    identity, feature = row['user_uuid'], row['feature_key']
                    secret = unseal(previous, identity, feature, row['ciphertext'])
                    connection.execute("""
                        UPDATE user_feature_credentials SET ciphertext=?, updated_at=?
                        WHERE user_id=? AND feature_key=?
                    """, (seal(replacement, identity, feature, secret), now(), row['user_id'], feature))
        except (CredentialError, sqlite3.Error):
            raise click.ClickException('Credential rotation failed. Verify both encryption keys and database access.') from None
        click.echo(f'Rotated {len(rows)} stored credential(s). Configure the new master key before starting MWS.')
