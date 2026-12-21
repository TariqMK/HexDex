"""HTTPS requests whose certificates the operating system checks, as it does for a browser.

Every download and the update check go through get(). Python's own list of trusted
roots can miss roots that Windows adds only on demand, so valid sites were refused.
"""
import ssl

import requests
import truststore
from requests.adapters import HTTPAdapter

CERTIFICATE_MESSAGE = ("Can't check the site's security certificate. Check the computer's date and time, "
                       "and any antivirus or VPN that inspects web traffic.")


def ssl_context():
    """Checks certificates with the operating system's own verifier."""
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


class SystemTrustAdapter(HTTPAdapter):
    """Makes requests use ssl_context(), directly and through a proxy."""

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, ssl_context=ssl_context(), **kwargs)

    def proxy_manager_for(self, proxy, **kwargs):
        kwargs["ssl_context"] = ssl_context()
        if proxy.lower().startswith("https"):
            kwargs["proxy_ssl_context"] = ssl_context()
        return super().proxy_manager_for(proxy, **kwargs)

    def cert_verify(self, conn, url, verify, cert):
        super().cert_verify(conn, url, verify, cert)
        if verify is True:
            # requests adds certifi's list here. The system's verifier decides alone.
            conn.ca_certs = None


def get(url, **kwargs):
    """requests.get, with certificates checked by the operating system."""
    with requests.Session() as session:
        session.mount("https://", SystemTrustAdapter())
        return session.get(url, **kwargs)


def is_certificate_error(error):
    """True if a refused certificate caused this requests error, however deeply it is wrapped."""
    pending, seen = [error], set()
    while pending:
        item = pending.pop()
        if not isinstance(item, BaseException) or id(item) in seen:
            continue
        if isinstance(item, ssl.SSLCertVerificationError):
            return True
        seen.add(id(item))
        pending += [*item.args, getattr(item, "reason", None), item.__cause__, item.__context__]
    return False
