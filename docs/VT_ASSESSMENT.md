# VirusTotal assessment

In a case in Malware Analysis or Packaging & Delivery, open
**Indicators → VT Assessment**. Save current edits before starting. The modal
shows the case number, title, eligible row count, and most recent assessment.
**Start new assessment** looks up existing VirusTotal reports across all saved
indicator sections. The job continues when you close the modal. Return to the
same case to check its progress.

Assessment accepts standalone `md5`, `sha1`, and `sha256` and their
`filename|md5`, `filename|sha1`, and `filename|sha256` forms from every saved
indicator section. Type names follow the existing case-insensitive indicator
catalog. For a composite such as
`folder name|payload.exe|44d88612fea8a8f36de82e1278abb02f`, only the portion
after the last pipe is sent. A composite requires a nonblank filename and a
valid hash. MD5, SHA1, and SHA256 must contain exactly 32, 40, and 64
hexadecimal characters respectively. It trims surrounding whitespace and ignores hexadecimal
case for requests to `GET /api/v3/files/{hash}`. The original values stay in
their rows. Other indicator types are skipped. Malformed supported hashes are
counted as invalid, and no request is made for them. The last-pipe parsing
applies to VT Assessment. STIX export still requires a single separator for
these composite values.

The summary separates eligible indicator rows from unique normalized hashes
assessed. Standalone and composite rows containing the same normalized hash share a
lookup. Hash aliases returned by VirusTotal can also share results. Each
original indicator row retains its VT status icon.
The file table groups found matches by canonical SHA256 and preserves each
source row. **Unverified** means the report did not establish download
eligibility. [VirusTotal file attributes](https://docs.virustotal.com/reference/files)

The Integrations column shows a compact **VT** status icon for file hashes.
Found reports open from the green icon. A crossed-out gray icon means Not
Found. Other icons show Not Assessed, Pending, Failed, or Invalid. The latest
outcome is stored per saved indicator and normalized hash. A failed retry
keeps the last successful report URL for future use. Older network report
associations remain readable in backups. Portable exports carry the status,
timestamp, report URL, and known availability. Local failure details remain
in MWS. Use **Save table** before assessing legacy rows without identities.

## Configuration and permissions

In personal **User Settings → Features**, enable **VirusTotal Assessment**,
save the preference, then save your VirusTotal API key. **Test Connection**
uses one lookup of the fixed public domain `example.com` and shares your
assessment request cooldown. It checks report access with the saved key.
Replacing a key requires an explicit **Save API Key** action. **Remove API Key**
clears the saved credential. Disabling the feature hides the assessment
button and blocks its endpoints. Your saved credential and case report
associations remain available when you re-enable the feature. Authorized
case readers can still view existing VT report badges.

Existing and new users start with the feature disabled. The previous
`VT_API_KEY` service environment variable is ignored. MWS resolves the initiating
account's credential before each external request. It uses standard HTTPS proxy
environment variables and TLS verification.

The installation accepts one active assessment at a time. Unique requests
are paced per account at 16 seconds by default. Set `MWS_VT_REQUEST_INTERVAL`
between 1 and 60 seconds if the account quota permits. Account for use of the
same credential outside MWS. MWS reuses results within an assessment, including
hash aliases returned by VirusTotal. On HTTP 429, it records the error,
observes Retry-After before additional lookups using that account, and ends
the assessment if the cooldown exceeds 60 seconds and another lookup is needed.

Starting an assessment requires Case read and update and Indicator read and
write. MWS checks case stage and required ownership, active account and role
permissions at start and before external lookups. Lookups are available for all
supported case classifications and send only the lookup identifier. Existing
assessment results require Case and Indicator read access. The web action uses
the session CSRF token and the REST action uses existing bearer authentication.

## VirusTotal connectivity

MWS connects to `https://www.virustotal.com/api/v3/` over verified HTTPS and
sends the initiating analyst's key in the `x-apikey` header. Test Connection
uses the read-only `GET /api/v3/domains/example.com` report. A successful
test confirms basic report access for the saved credential. Sample-download
access depends on the account's subscription and is separate.

Set `HTTPS_PROXY`, `HTTP_PROXY`, and `NO_PROXY` in the MWS service
environment as needed. Lowercase forms also work. For certificate trust,
MWS loads Python's default roots and the certifi roots when no CA override
is configured. The first configured CA override wins in this order:
`REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `SSL_CERT_FILE`. For TLS inspection,
configure an administrator-provided CA bundle that trusts the proxy's
signing CA. SSL certificate and hostname verification remain enabled.

For 401, check the saved API key and VirusTotal account status. For 403,
check the account's permission for the operation. A 404 on an indicator
means it was not found. For 429, wait for the account cooldown. For TLS
failures, check the CA bundle in the running Python service. For proxy,
DNS, or timeout failures, check connectivity from the MWS process.

Development diagnostics appear in the Flask terminal. In production, check
the WSGI service logs, for example `journalctl -u mare-work-sequencer`.
Log records contain the operation, status, endpoint template, duration,
timeout, exception class, and a reference ID. They omit credentials and
indicator values.

## Credential encryption and rotation

Generate a new 32-byte random key once, for example with
`openssl rand -hex 32`. Store the resulting 64 hexadecimal characters as
`MWS_CREDENTIAL_ENCRYPTION_KEY` in a protected service secret or a root-owned
environment file with mode 0600. Both example systemd services support
`/etc/mws/mws.env`. Reload systemd if the unit changed, then restart all MWS
workers with the same key. Padded URL-safe base64 is also supported, including the
44-character key generated by Fernet tooling. Both encodings must represent
32 bytes. Re-encoding the same bytes preserves access to credentials. MWS
loads the environment variable into Flask configuration at startup and
logs whether the key is absent, invalid, or accepted, without logging its
value. Use Flask's `--env-file mws.env` option for local development.
The key is required to save or use credentials.
The Personal Settings page displays a configuration error when it is
absent or malformed.

MWS uses PyCryptodome AES-256-GCM with a random nonce and authenticates each
ciphertext against the immutable account UUID and feature identifier. It keeps
the encrypted value in a separate table. Installation backups carry the
ciphertext. Case backups and RAW MIPs exclude personal credentials.
Back up the master key separately in your organization's secret store and
retain the corresponding key for each database backup. Losing the key makes
the credentials encrypted with it unrecoverable.

To rotate, stop all MWS workers and back up the database. Set
`MWS_CREDENTIAL_ENCRYPTION_KEY` to the current key and
`MWS_NEW_CREDENTIAL_ENCRYPTION_KEY` to a newly generated key in a protected
maintenance environment. With the same `MARE_DATA_DIR` as production, run
`.venv/bin/flask --app app rotate-credential-key` as the MWS service account.
The operation updates all credentials in one transaction. On success,
configure the service with the new key, remove the temporary rotation
variable, and restart the workers. Keep the previous key in protected backup
storage for older database snapshots.

## Persistence and API

Startup creates the assessment, result, report-association, and request-pacing
tables and indexes in the existing SQLite database. Deploy using the normal MWS
release procedure. Existing cases, indicators, CSV files, and Standard MIP
structure use their existing formats.

MWS records the latest job and per-row progress in SQLite. If the worker exits,
the partial results remain available and the job is treated as interrupted
after its heartbeat expires. Starting again replaces the previous result
snapshot. The audit log records the actor, case, assessment outcome, and
associated indicator identities.

Installation backups preserve the database. Case backups and RAW MIP exports
carry current VT associations and their original timestamps as optional case
metadata. Imports validate provider report URLs and local row associations.
Archives without the optional metadata remain supported. Portable archives
restore report links and omit assessment jobs and credentials.

- `GET /api/v1/cases/{case_id}/indicators/vt-assessment` returns eligibility,
  latest results and progress, and current VT report links.
- `POST /api/v1/cases/{case_id}/indicators/vt-assessment` starts an assessment
  and returns HTTP 202 with its job ID.
- Synchronous and asynchronous SDK clients expose
  `indicators.vt_assessment(case_id)` and
  `indicators.start_vt_assessment(case_id)`.

## MARE Tool and sample submission

This implementation covers report assessment. Sample acquisition, DropZone
storage, and JoeSandbox submission are pending. MWS had no transfer
configuration for those integrations. The neighboring MARE Tool checkout
provides `VirusTotalClient.download_hash_as_protected_zip`,
`DropZoneClient.upload`, and `JbxClient.submit_file`. The first two return a
local archive and upload metadata respectively. The JoeSandbox adapter invokes
the vendor CLI and returns stdout. The installed vendor CLI emits JSON, but
the MARE Tool adapter lacks a bounded service API that returns a validated
receipt, reconciles uncertain submissions, and resolves authorized report links.

The remaining cross-repository work is to expose a shared non-interactive
service under server configuration, verify the expected SHA256 from the
protected archive without extracting to a public location, and provide
structured submission, reconciliation, and report-status results. MWS still
needs a configured transfer policy and the authorized DropZone viewing
mechanism before it can use that service. MARE Tool and DropZone were inspected
locally and left unchanged. No live provider calls were used for verification.
