"""Verified HTTPS with environment proxy support and redirects disabled."""
import os
import ssl
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, build_opener as urllib_opener

import certifi


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TrustConfigurationError(ValueError):
    pass


def build_opener():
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
    # urllib installs the standard environment-aware ProxyHandler by default.
    return urllib_opener(HTTPSHandler(context=context), NoRedirect)




def build_local_http_opener():
    """Send an approved loopback request directly, with no redirects."""
    return urllib_opener(ProxyHandler({}), NoRedirect)
