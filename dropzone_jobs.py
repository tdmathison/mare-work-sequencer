"""Persistent DropZone orchestration. Provider injection is limited to testing."""
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Protocol

from flask import g, request, url_for

from authorization import has_permission
from dropzone import FEATURE, submission_readiness
from user_features import CredentialError, credential

LOGGER = logging.getLogger('app.dropzone')
HASH = re.compile(r'[a-f0-9]{64}')
UNAVAILABLE = 'Sample transfers are unavailable. This deployment has no authorized DropZone transfer provider.'
ACTIVE = ('Queued', 'Validating', 'Processing')
LEASE_SECONDS = 900


class ProviderError(Exception):
    """A provider failure with a known, safe classification."""

    messages = {
        'entitlement': 'The account does not have sample access entitlement.',
        'network': 'The provider could not be reached.',
        'tls': 'The provider TLS certificate could not be verified.',
        'receipt': 'DropZone returned an invalid upload receipt.',
    }

    def __init__(self, code):
        super().__init__(self.messages.get(code, 'The integration provider could not complete this file.'))


class Cancelled(Exception):
    pass


class TransferProvider(Protocol):
    def ready(self) -> bool: ...
    def authorize(self, user_id: int, case_id: int, destination: str, sha256: str) -> None: ...
    def transfer(self, destination: str, sha256: str, workspace: Path, cancelled) -> tuple[str, dict]: ...


def verified_receipt(artifact_hash, receipt):
    """Bind the receipt to the submitted bytes, independently of the sample hash."""
    if not isinstance(artifact_hash, str) or not HASH.fullmatch(artifact_hash) or not isinstance(receipt, dict):
        raise ProviderError('receipt')
    file_id = receipt.get('id')
    if (not isinstance(file_id, str) or not re.fullmatch(r'[a-f0-9]{32}', file_id)
            or receipt.get('sha256') != artifact_hash or receipt.get('is_archived') is not True):
        raise ProviderError('receipt')
    # Capability URLs and the provider's storage password are deliberately discarded.
    return file_id


def initialize(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS dz_jobs (
            id TEXT PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL, user_uuid TEXT NOT NULL, actor TEXT NOT NULL,
            destination TEXT NOT NULL, state TEXT NOT NULL, created TEXT NOT NULL, updated REAL NOT NULL,
            completed TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS dz_jobs_case ON dz_jobs(case_id);
        CREATE TABLE IF NOT EXISTS dz_items (
            job_id TEXT NOT NULL REFERENCES dz_jobs(id) ON DELETE CASCADE,
            case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
            destination TEXT NOT NULL, sha256 TEXT NOT NULL, state TEXT NOT NULL,
            indicator_ids TEXT NOT NULL, artifact_sha256 TEXT, file_id TEXT, error TEXT, completed TEXT,
            PRIMARY KEY(job_id, sha256)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS dz_no_duplicate ON dz_items(case_id, destination, sha256)
            WHERE state IN ('Queued','Validating','Processing','Completed','Interrupted');
    """)


def register_dropzone_jobs(app, db, case, now, saved_integrations):
    with app.app_context():
        initialize(db())

    def provider():
        return app.extensions.get('dropzone_test_provider') if app.testing else None

    def allowed(user, *permissions):
        return all(has_permission(user, permission, db()) for permission in permissions)

    def readiness(cid, user):
        if not user or not user['active'] or user['forced']:
            return None, 'The initiating account is unavailable.'
        editable = allowed(user, 'cases:read', 'cases:update', 'indicators:read', 'indicators:write', 'samples:export')
        if not editable:
            return None, 'Case, indicator, and sample export permissions are required.'
        state = submission_readiness(db(), user, case(cid), editable)
        if not state['enabled']:
            return None, 'Enable DropZone in Settings → Features.'
        if state.get('reason'):
            return state.get('address'), state['reason']
        try:
            credential(db(), user)
        except CredentialError as error:
            return state['address'], str(error)
        return state['address'], None

    def candidates(cid):
        eligible = {}
        for identity, report in saved_integrations(cid).items():
            sha = report.get('sha256')
            if (report.get('status') == 'found' and isinstance(sha, str) and HASH.fullmatch(sha)
                    and report.get('url') == f'https://www.virustotal.com/gui/file/{sha}'):
                eligible.setdefault(sha, []).append(identity)
        return eligible

    def event(actor, cid, action, reference):
        db().execute('INSERT INTO audit(actor,action,created) VALUES(?,?,?)',
                     (actor, f'DropZone {action} for case {cid} ({reference})', now()))

    def interrupt(cid):
        stale = db().execute("""
            SELECT id, actor FROM dz_jobs WHERE case_id=? AND state IN ('Queued','Validating','Processing') AND updated<?
        """, (cid, time.time() - LEASE_SECONDS)).fetchall()
        for job in stale:
            stamp = now()
            db().execute("UPDATE dz_jobs SET state='Interrupted', completed=? WHERE id=?", (stamp, job['id']))
            db().execute("""UPDATE dz_items SET state='Interrupted', completed=?,
                         error='The worker was interrupted. Verify the destination before retrying.'
                         WHERE job_id=? AND state IN ('Queued','Validating','Processing')""", (stamp, job['id']))
            event(job['actor'], cid, 'job interrupted', job['id'])

    def worker(jid, cid, adapter):
        from backup_workspace import lock

        def cancelled():
            job = db().execute('SELECT cancel_requested,state FROM dz_jobs WHERE id=?', (jid,)).fetchone()
            return job is None or job['cancel_requested'] or job['state'] not in ACTIVE

        def update(sha, state, error=None, receipt=None):
            artifact, file_id = receipt or (None, None)
            with db():
                changed = db().execute("""UPDATE dz_items SET state=?, error=?, artifact_sha256=?, file_id=?, completed=?
                             WHERE job_id=? AND sha256=? AND state IN ('Queued','Validating','Processing')""",
                             (state, error, artifact, file_id, now(), jid, sha)).rowcount
                if changed:
                    event(job['actor'], cid, f'file {state.lower()}', f"{jid} {job['destination']} {sha}")
                db().execute('UPDATE dz_jobs SET updated=? WHERE id=?', (time.time(), jid))

        backup = app.extensions['backup_workspace']
        with lock(backup.maintenance, False), app.app_context():
            with db():
                claimed = db().execute("""UPDATE dz_jobs SET state='Validating',updated=?
                                        WHERE id=? AND state='Queued'""", (time.time(), jid)).rowcount
                if not claimed:
                    return
                job = db().execute('SELECT * FROM dz_jobs WHERE id=?', (jid,)).fetchone()
                event(job['actor'], cid, 'job started', f"{jid} {job['destination']}")
            items = db().execute('SELECT sha256,indicator_ids FROM dz_items WHERE job_id=? ORDER BY sha256', (jid,)).fetchall()
            for item in items:
                sha = item['sha256']
                try:
                    if cancelled():
                        raise Cancelled()
                    with db():
                        claimed_item = db().execute("""UPDATE dz_items SET state='Validating'
                            WHERE job_id=? AND sha256=? AND state='Queued'""", (jid, sha)).rowcount
                        if not claimed_item:
                            raise Cancelled()
                        db().execute('UPDATE dz_jobs SET updated=? WHERE id=?', (time.time(), jid))
                    user = db().execute('SELECT * FROM users WHERE id=? AND user_uuid=?',
                                        (job['user_id'], job['user_uuid'])).fetchone()
                    destination, reason = readiness(cid, user)
                    if reason or destination != job['destination']:
                        update(sha, 'Failed', reason or 'The approved destination changed.')
                        continue
                    if sorted(candidates(cid).get(sha, ())) != sorted(json.loads(item['indicator_ids'])):
                        update(sha, 'Failed', 'Saved file associations changed. Refresh the case before retrying.')
                        continue
                    adapter.authorize(user['id'], cid, destination, sha)
                    if cancelled():
                        raise Cancelled()
                    with db():
                        claimed_item = db().execute("UPDATE dz_jobs SET state='Processing',updated=? WHERE id=? AND state IN ('Validating','Processing') AND cancel_requested=0",
                                     (time.time(), jid)).rowcount
                        if not claimed_item:
                            raise Cancelled()
                        db().execute("UPDATE dz_items SET state='Processing' WHERE job_id=? AND sha256=? AND state='Validating'",
                                     (jid, sha))
                    # Scratch space is outside the application data and case trees.
                    with tempfile.TemporaryDirectory(prefix='mws-dz-', dir='/tmp') as workspace:
                        os.chmod(workspace, 0o700)
                        artifact, receipt = adapter.transfer(destination, sha, Path(workspace), cancelled)
                        file_id = verified_receipt(artifact, receipt)
                    # Preserve a verified remote success even if cancellation was requested in flight.
                    update(sha, 'Completed', receipt=(artifact, file_id))
                except Cancelled:
                    update(sha, 'Cancelled')
                except ProviderError as error:
                    update(sha, 'Failed', str(error))
                except Exception as error:
                    LOGGER.error('DropZone worker failed job=%s exception=%s', jid, type(error).__name__)
                    update(sha, 'Failed', 'Unexpected integration failure. Review the application logs.')
            with db():
                states = {row[0] for row in db().execute('SELECT state FROM dz_items WHERE job_id=?', (jid,))}
                outcome = 'Completed' if 'Completed' in states else 'Cancelled' if states == {'Cancelled'} else 'Failed'
                changed = db().execute("""UPDATE dz_jobs SET state=?,updated=?,completed=?
                    WHERE id=? AND state IN ('Queued','Validating','Processing')""",
                    (outcome, time.time(), now(), jid)).rowcount
                if changed:
                    event(job['actor'], cid, f'job {outcome.lower()}', jid)

    @app.route('/cases/<int:cid>/dropzone/jobs', methods=['GET', 'POST'])
    def dropzone_jobs(cid):
        if not allowed(g.user, 'cases:read', 'indicators:read'):
            return {'error': 'Case and indicator read permissions are required.'}, 403
        case(cid)
        adapter = provider()
        destination, reason = readiness(cid, g.user)
        unavailable = UNAVAILABLE if not adapter or not adapter.ready() else None
        if request.method == 'GET':
            if not app.testing:
                return {'reason': reason or unavailable, 'destination': destination, 'jobs': []}, 200, {'Cache-Control': 'no-store'}
            with db():
                db().execute('BEGIN IMMEDIATE')
                interrupt(cid)
            return {'reason': reason or unavailable, 'destination': destination, 'jobs': [
                {**{key: job[key] for key in ('id', 'destination', 'state', 'created', 'completed')},
                 'cancel_url': url_for('cancel_dropzone_job', cid=cid, job_id=job['id'])
                 if job['user_uuid'] == g.user['user_uuid'] and job['state'] in ACTIVE and not job['cancel_requested']
                 and allowed(g.user, 'cases:update') else None, 'files': [{**dict(row), 'indicator_ids': json.loads(row['indicator_ids'])} for row in db().execute(
                    'SELECT sha256,state,file_id,error,indicator_ids FROM dz_items WHERE job_id=? ORDER BY sha256', (job['id'],)
                )]} for job in db().execute(
                    'SELECT id,destination,state,created,completed,user_uuid,cancel_requested FROM dz_jobs WHERE case_id=? ORDER BY rowid DESC', (cid,)
                )
            ]}, 200, {'Cache-Control': 'no-store'}

        job_id = uuid.uuid4().hex
        if reason or unavailable:
            # This rejection is intentionally a successful audit write even when HTTP reports an error.
            with db():
                event(g.user['username'], cid, 'submission rejected', job_id)
            return {'error': reason or unavailable}, 403 if reason else 503
        hashes = request.form.getlist('sha256')
        confirmation_id = request.form.get('request_id', '')
        if (not re.fullmatch(r'[a-f0-9]{32}', confirmation_id) or request.form.get('confirmed') != '1' or request.form.get('destination') != destination
                or not 1 <= len(hashes) <= 100 or not all(HASH.fullmatch(value) for value in hashes)):
            return {'error': 'Confirm the approved destination and select 1–100 saved files.'}, 400
        with db():
            db().execute('BEGIN IMMEDIATE')
            destination_now, reason = readiness(cid, g.user)
            eligible = candidates(cid)
            if reason or destination != destination_now or any(value not in eligible for value in hashes):
                return {'error': reason or 'Saved file associations or destination changed. Refresh and try again.'}, 409
            interrupt(cid)
            prior = db().execute('SELECT case_id,user_uuid,destination FROM dz_jobs WHERE id=?',
                                 (confirmation_id,)).fetchone()
            if prior:
                identity = (cid, g.user['user_uuid'], destination)
                if tuple(prior) != identity:
                    return {'error': 'Invalid confirmation identifier. Refresh and try again.'}, 409
                event(g.user['username'], cid, 'duplicate confirmation prevented', confirmation_id)
                return {'message': 'This confirmation already has a submission.', 'existing': [confirmation_id]}, 200
            job_id = confirmation_id
            existing = db().execute("""SELECT DISTINCT job_id FROM dz_items
                WHERE case_id=? AND destination=? AND sha256 IN (""" + ','.join('?' for _ in hashes) + """)
                AND state IN ('Queued','Validating','Processing','Completed','Interrupted')""", (cid, destination, *hashes)).fetchall()
            if existing:
                event(g.user['username'], cid, 'duplicate submission prevented', job_id)
                return {'message': 'A selected file already has an active, completed, or interrupted submission. Review its status before retrying.',
                        'existing': [row['job_id'] for row in existing]}, 200
            db().execute('INSERT INTO dz_jobs VALUES(?,?,?,?,?,?,?,?,?,NULL,0)',
                         (job_id, cid, g.user['id'], g.user['user_uuid'], g.user['username'],
                          destination, 'Queued', now(), time.time()))
            db().executemany('INSERT INTO dz_items VALUES(?,?,?,?,?,?,NULL,NULL,NULL,NULL)',
                             ((job_id, cid, destination, sha, 'Queued', json.dumps(eligible[sha]))
                              for sha in sorted(set(hashes))))
            event(g.user['username'], cid, 'submission requested and authorized for processing', f'{job_id} {destination}')
        try:
            threading.Thread(target=worker, args=(job_id, cid, adapter), daemon=True).start()
        except RuntimeError:
            with db():
                db().execute("UPDATE dz_jobs SET state='Failed',completed=? WHERE id=?", (now(), job_id))
                db().execute("UPDATE dz_items SET state='Failed',error=?,completed=? WHERE job_id=?",
                             ('Could not start the worker.', now(), job_id))
                event(g.user['username'], cid, 'worker start failed', job_id)
            return {'error': 'Could not start the DropZone submission worker.'}, 503
        return {'id': job_id, 'state': 'Queued'}, 202

    @app.post('/cases/<int:cid>/dropzone/jobs/<job_id>/cancel')
    def cancel_dropzone_job(cid, job_id):
        if not allowed(g.user, 'cases:read', 'cases:update', 'indicators:read'):
            return {'error': 'Case update and indicator read permissions are required.'}, 403
        with db():
            db().execute('BEGIN IMMEDIATE')
            job = db().execute("""SELECT state FROM dz_jobs WHERE id=? AND case_id=? AND user_uuid=?
                                AND state IN ('Queued','Validating','Processing') AND cancel_requested=0""",
                               (job_id, cid, g.user['user_uuid'])).fetchone()
            changed = job is not None
            if job and job['state'] == 'Queued':
                db().execute("UPDATE dz_jobs SET state='Cancelled',cancel_requested=1,completed=? WHERE id=?",
                             (now(), job_id))
                db().execute("UPDATE dz_items SET state='Cancelled',completed=? WHERE job_id=?", (now(), job_id))
                event(g.user['username'], cid, 'job cancelled', job_id)
            elif job:
                db().execute('UPDATE dz_jobs SET cancel_requested=1 WHERE id=?', (job_id,))
                event(g.user['username'], cid, 'cancellation requested', job_id)
        if not changed:
            return {'error': 'No cancellable submission belongs to this account.'}, 404
        return {'message': 'Cancellation requested.'}, 202
