"""Transport for the stable DropZone acquisition API's JSON metadata."""
import http.client
import ipaddress
import json
import re
import ssl
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request

from vt_assessment import build_opener, TrustConfigurationError

ACQUISITIONS = '/api/v1/files/acquisitions/'
PROBE_ENDPOINT = ACQUISITIONS + '{job_id}'
KNOWN_CODES = frozenset("""
    authentication_required permission_denied job_not_found invalid_hash unsupported_provider
    user_busy queue_full invalid_credentials provider_permissions disabled missing_credentials
    credential_unavailable unavailable not_found report_unavailable content_unavailable
    rate_limited quota_exhausted provider_unreachable provider_response proxy_failure
    proxy_authentication tls_verification tls_failure timeout too_large insufficient_storage
    hash_mismatch interrupted ingestion_failed file_deleted
""".split())


def destination(value, *, allow_http=False):
    if not isinstance(value, str) or len(value) > 300 or not re.fullmatch(
        r'https?://(?:[A-Za-z0-9.-]+|\[[0-9a-f:.]+\])(?::[0-9]{1,5})?/?',
        value, re.IGNORECASE | re.ASCII,
    ):
        raise ValueError('Enter a valid DropZone server origin, such as https://dropzone.example.org.')
    parsed = urlsplit(value)
    if parsed.scheme == 'http' and not allow_http:
        raise ValueError('HTTP DropZone connections are disabled. Use HTTPS or enable '
                         'MWS_DROPZONE_ALLOW_HTTP in the development environment.')
    host = parsed.hostname
    if parsed.netloc.startswith('['):
        host = f'[{ipaddress.IPv6Address(host)}]'
    elif not host or not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                             for label in host.split('.')):
        raise ValueError('Enter a valid DropZone hostname.')
    port = parsed.port
    if port == 0:
        raise ValueError('Enter a valid DropZone port.')
    default_port = 80 if parsed.scheme == 'http' else 443
    return f'{parsed.scheme}://{host}' + (f':{port}' if port and port != default_port else '')


def identifier(value):
    if not isinstance(value, str) or len(value) != 36 or str(uuid.UUID(value)) != value:
        raise ValueError('DropZone returned an invalid identifier.')
    return value


def details_url(origin, file_id, *, allow_http=False):
    # Stable main's authenticated browser route, independent of its download APIs.
    return destination(origin, allow_http=allow_http) + '/admin/files/' + identifier(file_id)


def error_code(value):
    return value if isinstance(value, str) and value in KNOWN_CODES else 'unexpected_response'


class DropZoneError(ValueError):
    def __init__(self, code, status=None):
        self.code, self.status = code, status
        messages = {
            'authentication_required': 'DropZone authentication required. Check the API token.',
            'permission_denied': 'DropZone permission denied. The token and its owner need acquisition access.',
            'unsupported_api': 'The required DropZone acquisition status capability is unavailable (unsupported API). '
                               'Check that the server exposes the DropZone v1 acquisition status endpoint.',
            'invalid_probe_request': 'DropZone rejected the connection test request (HTTP 400). '
                                     'Check the configured server hostname, reverse proxy, and DropZone API version.',
            'probe_invalid_host': 'DropZone rejected the HTTP Host header. Use an origin whose hostname '
                                  'is allowed by DropZone, and check the reverse proxy Host forwarding.',
            'probe_redirect': 'DropZone redirected the connection test. Use the final DropZone server origin.',
            'probe_invalid_json': 'DropZone returned invalid JSON during the connection test.',
            'unexpected_response': 'DropZone returned an unexpected API response.',
            'connection_timeout': 'The connection to DropZone timed out.',
            'server_unreachable': 'The DropZone server is unreachable. Check the URL, network, and proxy settings.',
            'certificate_verification': 'DropZone TLS certificate verification failed. Check the trusted CA configuration.',
            'tls_failure': 'A verified TLS connection to DropZone could not be established.',
            'tls_configuration': 'DropZone TLS trust could not be configured. Check the CA bundle path.',
        }
        super().__init__(messages.get(code, 'DropZone: ' + code.replace('_', ' ') + '.'))


class DropZoneClient:
    def __init__(self, origin, token, connect_timeout, read_timeout, *, allow_http=False, verify_tls=True):
        self.origin = destination(origin, allow_http=allow_http)
        self.token = token
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        try:
            if verify_tls:
                self.opener = build_opener()
            else:
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
                self.opener = build_opener(context=context)
        except TrustConfigurationError:
            raise DropZoneError('tls_configuration') from None

    def request(self, path, expected, payload=None, probe=False):
        headers = {'Authorization': 'Bearer ' + self.token, 'Accept': 'application/json'}
        data = None
        if payload is not None:
            headers['Content-Type'] = 'application/json'
            data = json.dumps(payload).encode()
        status = None
        try:
            try:
                response = self.opener.open(Request(self.origin + path, data=data, headers=headers),
                                            timeout=self.connect_timeout)
            except HTTPError as error:
                response = error
            with response:
                status = response.code
                stream = response.fp
                if status >= 400 and isinstance(stream, http.client.HTTPResponse):
                    stream = stream.fp
                socket = getattr(getattr(stream, 'raw', None), '_sock', None)
                if socket is not None:
                    socket.settimeout(self.read_timeout)
                if probe:
                    code = {
                        400: 'invalid_probe_request', 401: 'authentication_required', 403: 'permission_denied',
                        405: 'unsupported_api', 422: 'invalid_probe_request', 501: 'unsupported_api',
                    }.get(status)
                    if 300 <= status < 400:
                        code = 'probe_redirect'
                    if (status == 400 and response.headers.get_content_type() == 'text/plain' and
                            response.read(64).strip() == b'Invalid host header'):
                        code = 'probe_invalid_host'
                    if code:
                        raise DropZoneError(code, status)
                if response.headers.get_content_type() != 'application/json':
                    code = 'unexpected_response' if probe and status != 404 else 'unsupported_api'
                    raise DropZoneError(code, status)
                body = response.read(65537)
                try:
                    result = json.loads(body) if len(body) <= 65536 else None
                except ValueError:
                    if probe:
                        raise DropZoneError('probe_invalid_json', status) from None
                    raise
                if not isinstance(result, dict):
                    raise DropZoneError('unexpected_response', status)
                if probe:
                    detail = result.get('detail')
                    if status != 404:
                        raise DropZoneError('unexpected_response', status)
                    if not isinstance(detail, dict) or detail.get('code') != 'job_not_found':
                        raise DropZoneError('unsupported_api', status)
                    if not isinstance(detail.get('message'), str) or not detail['message']:
                        raise DropZoneError('unexpected_response', status)
                    return status
                if status != expected:
                    detail = result.get('detail')
                    code = error_code(detail.get('code')) if isinstance(detail, dict) else 'unexpected_response'
                    if status in (401, 403) and code == 'unexpected_response':
                        code = 'authentication_required' if status == 401 else 'permission_denied'
                    raise DropZoneError(code, status)
                return result
        except DropZoneError:
            raise
        except (OSError, ValueError, http.client.HTTPException) as error:
            if not probe:
                raise DropZoneError('transport_or_invalid_response') from None
            reason = error.reason if isinstance(error, URLError) else error
            if isinstance(reason, ssl.SSLCertVerificationError):
                code = 'certificate_verification'
            elif isinstance(reason, ssl.SSLError):
                code = 'tls_failure'
            elif isinstance(reason, TimeoutError):
                code = 'connection_timeout'
            elif isinstance(error, OSError):
                code = 'server_unreachable'
            else:
                code = 'unexpected_response'
            raise DropZoneError(code, status) from None

    def verify(self):
        # Stable v1 authorizes the token before looking up the job. A fresh job ID
        # uses the normal UUID format and is overwhelmingly unlikely to name a stored job.
        return self.request(ACQUISITIONS + str(uuid.uuid4()), 404, probe=True)

    def submit(self, digest):
        return self.request('/api/v1/files/acquire', 202, {'provider': 'virustotal', 'file_hash': digest})

    def status(self, job_id):
        return self.request(ACQUISITIONS + identifier(job_id), 200)


def job_identity(body, origin, algorithm, digest, job_id=None):
    remote_id = identifier(body.get('id'))
    if (job_id is not None and job_id != remote_id or
            body.get('status_url') != origin + ACQUISITIONS + remote_id or
            body.get('provider') != 'virustotal' or body.get('hash_type') != algorithm or
            body.get('requested_hash') != digest):
        raise ValueError('DropZone returned mismatched job metadata.')
    return remote_id


def job_metadata(body, origin, algorithm, digest, job_id=None):
    remote_id = job_identity(body, origin, algorithm, digest, job_id)
    state = body.get('status')
    if state in ('pending', 'in_progress'):
        return remote_id, 'pending', None, None
    if state == 'completed' and isinstance(body.get('file'), dict):
        file = body['file']
        if file.get(algorithm) != digest:
            raise ValueError('DropZone returned mismatched file metadata.')
        return remote_id, 'confirmed', identifier(file.get('id')), None
    error = body.get('error')
    code = error_code(error.get('code')) if isinstance(error, dict) else 'unexpected_response'
    if state == 'failed' or (state == 'completed' and code == 'file_deleted'):
        return remote_id, 'failed', None, code
    raise ValueError('DropZone returned an unsupported job state.')
