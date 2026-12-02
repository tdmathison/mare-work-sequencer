# DropZone connection setup

In personal **Settings → Features**, enable **DropZone** and save the
preference. Enter the exact approved base address, including any deployment
prefix, and your personal API token. Use HTTPS unless the local development
exception below is enabled. **Archive Password** defaults
to `infected`. You can enter a replacement and reveal the value you are
currently typing using **Show password**. A blank password or token field
keeps the saved value. **Remove API Token** clears it explicitly. Replace or
remove the existing token before switching to a different approved address.
Disabling the feature retains the configuration.

Credentials use the existing `MWS_CREDENTIAL_ENCRYPTION_KEY` and are encrypted
for the owning account. The browser receives the saved address and configured indicators for the archive
password and token. Both secret fields remain masked and empty after saving.
The encryption and recovery setup is documented in the
[README](../README.md#credential-encryption).

## Deployment

Set `MWS_DROPZONE_APPROVED_URLS` in the MWS service environment to a
comma-separated list of exact approved base URLs, then restart MWS. HTTPS
is required by default.
For example, `https://dropzone.example.test/dz` allows that deployment prefix.
Different ports and base paths require separate approval. Credentials,
query strings, fragments, traversal segments, percent-encoded paths, and
redirects are rejected. Choose only trusted internal deployments and keep
their DNS and outbound routing under administrative control.

For local development only, opt in to HTTP and approve the exact loopback
address in the MWS service environment:

```dotenv
MWS_DROPZONE_ALLOW_LOCAL_HTTP=true
MWS_DROPZONE_APPROVED_URLS=http://localhost:5000/dz
```

`MWS_DROPZONE_ALLOW_LOCAL_HTTP` defaults to false. Only literal loopback IPs
and the exact hostname `localhost` qualify. MWS connects directly and does
not use environment proxies for these HTTP requests. `localhost` connects
to `127.0.0.1` with the original Host header. Use `http://[::1]:5000`
as the approved address for an IPv6-only service. Match the actual port
and base path in the allowlist. Leave the option off in production. HTTPS
services still require trusted certificates, including for local servers.

MWS uses its existing verified TLS and environment-proxy support. For a
private CA, use a trusted PEM bundle readable by MWS. For a self-signed
deployment, the trust bundle must contain the approved trust certificate and
the URL must match its subject alternative name. Bundle precedence is
`REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, then `SSL_CERT_FILE`. Add the private
trust certificate to a bundle that also supports the other HTTPS services
used by MWS. Restart after editing the service environment.

Startup creates a small SQLite table for personal DropZone addresses. The
existing feature and ciphertext tables hold enablement and secrets. The change
uses the existing Python dependencies and applies to root and subpath deployments.

## Test Connection

The test sends a bearer-authenticated **GET /api/v1/files?limit=1** to the
approved deployment. The documented endpoint requires `files:read`. MWS
checks the HTTP result and discards the response body because DropZone can
return archive passwords in its file metadata. The test shows progress and its result in the Features panel. It does not create or
transfer a file. A successful result confirms read access. DropZone's separate
upload contract requires `files:write`.

For authentication failures, replace the personal token. For permission
failures, check the token scope. For redirects, check the configured base path
and reverse proxy routing. For TLS or network failures, verify the CA bundle
and outbound proxy configuration from the MWS service environment.

## File review and transfer capabilities

Saved VirusTotal Found results show a neutral **DZ** icon for an enabled
DropZone feature. With approved settings and case permissions, **Submit to
DropZone** opens a review of saved results grouped by canonical SHA256.
Review reads saved VirusTotal results. Opening the dialog and changing
selection do not create a job. The submission interface requires a separate
confirmation of the selected files and destination. Production submission
is unavailable until there is an authorized provider.

MWS, MARE Tool, and DropZone are independent applications. MARE Tool is a
reference for the API contracts. MWS connection testing uses DropZone REST
directly and needs no MARE Tool installation or separate archive service.

| Component | Verified contract |
| --- | --- |
| VirusTotal Intelligence | The ZIP API authenticates with `x-apikey` and accepts file hashes and an optional caller-supplied password. ZIP creation returns an ID and processing state. The completed job has a signed, time-limited download URL. File report access alone does not establish Intelligence sample or ZIP entitlement. |
| Personal MWS archive password | The saved value defaults to `infected` and is reserved for the password on a future VirusTotal ZIP request. The current connection test and review do not use it. |
| DropZone | The upload API accepts multipart field `sample` and a bearer token with `files:write`. The reviewed implementation applies its server-wide upload-protection settings. It computes hashes over the uploaded bytes and creates its own AES ZIP when protection is enabled. The endpoint has no per-request password field. If the uploaded object is itself a ZIP, DropZone hashes and may wrap that ZIP as an opaque file. Its SHA256 is then the archive's hash. |

VirusTotal documents [ZIP creation and password settings](https://docs.virustotal.com/reference/create-zip-files)
and [signed ZIP download URLs](https://docs.virustotal.com/reference/zip-files-download-url).
The DropZone contract was checked against the local API documentation and
the `app/main.py` and `app/storage.py` implementations.

### Submission lifecycle

The former review-only message came from `submission_readiness()` in
`dropzone.py` and was rendered by `templates/indicators.html`. The review
previously called only the saved VirusTotal report endpoint. There was no
registered transfer service.

`dropzone_jobs.py` checks case and indicator permissions, sample export
permission, personal feature configuration, approved destination, and
credential availability. The worker rechecks those conditions and the
saved VirusTotal identity, then delegates external authorization and
processing to the provider. Only a Flask testing application can inject the
synthetic provider. The production file-list connection check verifies read
access. Sample access and upload authorization require separate checks in
an approved provider.

Application startup calls `register_dropzone_jobs()` to initialize the job
tables and register the case-scoped submission, status, and cancellation
routes. The `TransferProvider` interface supplies readiness, authorization,
and transfer operations. The only provider lookup is
`app.extensions['dropzone_test_provider']` in Flask testing mode. There is
currently no production adapter or environment setting that registers one.
With otherwise valid settings and authorization, a production submission
returns HTTP 503 and the dialog explains why it is disabled. Production job
status currently returns an empty history because all implemented transfer
outcomes are synthetic.

SQLite creates `dz_jobs` and `dz_items` at startup. This is an additive
migration with no case or VirusTotal result rewrite. Jobs record the
initiator, destination, timestamps and aggregate state. Each file retains
its canonical SHA256, indicator references, status, and either a sanitized
error or verified receipt fields. Reusing the same confirmation ID returns
the original job. A unique index blocks overlapping active, completed and
interrupted submissions for the same case, destination and hash.

Jobs and files begin queued, pass through validation and processing, and
finish completed, failed, cancelled, or interrupted. The dialog shows
counts and per-file results. Cancellation is cooperative during processing.
A status request marks jobs with no progress for 15 minutes interrupted.
Interrupted submissions block duplicate attempts because the destination
may already have received the file.

Providers receive a private temporary directory for each file. The
directory is removed on normal return, failure and cooperative cancellation.
An abrupt process or host termination can leave that directory behind.
Application startup has no orphan-directory cleanup or job resumption.
In the synthetic workflow, status polling marks stale jobs interrupted
after the existing timeout. Cooperative interruption allows the worker to
exit its temporary-directory context and clean up.
The test provider uses harmless synthetic data. Production review and
connection testing create no transfer artifacts.

### Receipts, icons and exports

The receipt check requires an archived response, a valid DropZone file ID,
and a hash matching the submitted artifact's SHA256. The canonical sample
SHA256 and submitted artifact SHA256 describe different objects. The receipt
alone cannot authenticate the contents of an archive.

Persisted outcomes drive the group of indicator rows with the same
canonical hash. The DZ icon is outlined for eligible files, pending for
active work, green for a verified receipt, amber for failure or interruption,
and neutral for cancellation. Green icons have no download link. The
reviewed browser download path contains a capability token and the reviewed
API exposes no approved authenticated browser record page. MWS retains the
file ID and destination and discards response links and passwords.

Lifecycle audit entries track requests, authorization, starts, outcomes,
cancellation and duplicate protection using case, actor and available
destination and file identifiers. Provider errors are classified without
logging credentials, URLs from receipts or artifact contents. Portable case
backups and RAW MIPs omit these test-only job outcomes. Standard MIPs and
indicator CSV keep their existing formats. Installation database backups
retain the job tables and existing encrypted personal credentials. They
exclude the temporary workspaces. Portable history support for real
receipts remains pending production integration.

### Deployment and remaining work

Use the exact approved address and the existing credential encryption key
on the MWS server. The local HTTP exception above is opt-in for loopback.
Keep HTTPS and certificate verification enabled in production. For the
synthetic regression tests, run:

```sh
.venv/bin/python -m pytest -q tests/test_dropzone_jobs.py tests/test_dropzone.py tests/test_vt_assessment.py tests/test_base_path.py
node tests/browser/vt-assessment.cjs
MWS_BASE_PATH=/mws node tests/browser/vt-assessment.cjs
```

Production transfer requires an approved provider, entitlement to access
the assessed sample, authorization to write to DropZone, and a reviewed
way to verify that the protected artifact contains the expected sample.
No separate verification service or MARE Tool runtime is required by this
architecture. Administrator configuration alone cannot enable transfers.
An approved adapter would need application startup registration, per-user
authorization using the initiating account, and production history handling
that excludes synthetic outcomes. A successful file-list connection test
confirms `files:read`. The separate upload permission is `files:write`.
VirusTotal file report access and a readable DropZone endpoint leave
sample entitlement and upload authorization unverified.

### Regression baseline

The following failures reproduced on an isolated export of `main` at
`870b650` using the same Python environment. They are independent of
DropZone provider availability.

| Test area | Failure on main |
| --- | --- |
| Audit | The date-group assertion expects the date immediately after the opening summary tag. The template places it on a separate line. |
| Family aliases | The alias search response is missing the expected family choice. |
| MIP search | RAW import redirects to the import review page. The test expects a redirect to the application root. |
| Report media | The test's expected autosave predicate is absent from the report workspace script. |
| Workflow lifecycle | A samples directory exists where the test expects no directory. |
| Workflow completion | The expected report-review blocker text is absent. |
| Workflow stage permissions | The archive request returns HTTP 302. The test expects HTTP 200. |
| Sample tests | `tests/test_samples.py:21` raises an `IndentationError` during collection. |
