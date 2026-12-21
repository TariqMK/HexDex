"""Tests that every HTTPS request checks certificates with the operating system (no network)."""
import os
import ssl
import sys
import unittest
from unittest import mock

import requests
import truststore
import urllib3

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app  # noqa: E402
import update_check as uc  # noqa: E402

CERTIFICATE_MESSAGE = ("Can't check the site's security certificate. Check the computer's date and time, "
                       "and any antivirus or VPN that inspects web traffic.")


def failing_with(error):
    """Make every HTTPS connection fail the way urllib3 reports a failed handshake."""
    def urlopen(pool, method, url, **kwargs):
        raise urllib3.exceptions.MaxRetryError(pool, url, urllib3.exceptions.SSLError(error))
    return mock.patch.object(urllib3.HTTPSConnectionPool, "urlopen", autospec=True, side_effect=urlopen)


class ContextTests(unittest.TestCase):
    """Each request in the app reaches urllib3 with a truststore context."""

    def pool_used_by(self, action, env=None):
        pools = []

        def urlopen(pool, method, url, **kwargs):
            pools.append(pool)
            raise urllib3.exceptions.MaxRetryError(pool, url, OSError("stop here"))
        with mock.patch.object(urllib3.HTTPSConnectionPool, "urlopen", autospec=True, side_effect=urlopen), \
                mock.patch.dict(os.environ, env or {}):
            with self.assertRaises((requests.RequestException, uc.UpdateCheckError)):
                action()
        self.assertEqual(len(pools), 1)
        return pools[0]

    def assertSystemVerified(self, pool):
        context = pool.conn_kw.get("ssl_context")
        self.assertIsInstance(context, truststore.SSLContext)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertEqual(pool.cert_reqs, "CERT_REQUIRED")
        self.assertIsNone(pool.ca_certs, "certifi's list must not be added to the system's")

    def test_update_check(self):
        self.assertSystemVerified(self.pool_used_by(lambda: uc.fetch_latest_release("v1.0.0")))

    def test_scan_downloads(self):
        for url in (f"{app.POKEAPI_BASE}/move/1", "https://raw.githubusercontent.com/PokeAPI/sprites/1.png"):
            self.assertSystemVerified(self.pool_used_by(lambda: app.fetch_with_progress(url, timeout=10)))

    def test_through_a_proxy(self):
        for proxy in ("http://127.0.0.1:9", "https://127.0.0.1:9"):
            pool = self.pool_used_by(lambda: uc.fetch_latest_release("v1.0.0"),
                                     {"HTTPS_PROXY": proxy, "https_proxy": proxy, "NO_PROXY": "", "no_proxy": ""})
            self.assertIsNotNone(pool.proxy)
            self.assertSystemVerified(pool)


class CertificateMessageTests(unittest.TestCase):
    BAD_CERTIFICATE = ssl.SSLCertVerificationError(1, "unable to get issuer certificate")

    def update_message(self):
        with self.assertRaises(uc.UpdateCheckError) as ctx:
            uc.fetch_latest_release("v1.0.0")
        return str(ctx.exception)

    def test_update_check(self):
        with failing_with(self.BAD_CERTIFICATE):
            self.assertEqual(self.update_message(), CERTIFICATE_MESSAGE)

    def test_other_tls_failure_is_not_a_certificate_error(self):
        with failing_with(ssl.SSLError(1, "handshake failure")):
            self.assertIn("Can't reach GitHub", self.update_message())

    def test_scan(self):
        with failing_with(self.BAD_CERTIFICATE), mock.patch.object(app, "scan_progress") as progress, \
                self.assertLogs("hexdex.network", "WARNING") as logs:
            with self.assertRaises(requests.exceptions.SSLError):
                app.fetch_with_progress(f"{app.POKEAPI_BASE}/move/1", timeout=10)
        self.assertIn(CERTIFICATE_MESSAGE, progress.call_args.args[0])
        self.assertIn("certificate", logs.output[0])


if __name__ == "__main__":
    unittest.main()
