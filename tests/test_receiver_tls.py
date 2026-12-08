"""Receiver TLS configuration and listeners (master/tls_config.py,
master/receiver.py build_servers). Generated keys, loopback only."""

import http.client
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "master"))

import infraguard_alerts  # noqa: E402
import tls_config  # noqa: E402


def openssl(*args):
    subprocess.run(["openssl", *args], check=True, capture_output=True)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Fixtures:
    """Certificates generated once for the module."""

    def __init__(self, base):
        self.dir = Path(base)
        d = self.dir
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
                "-keyout", d / "good.key", "-out", d / "good.crt",
                "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1")
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=other",
                "-keyout", d / "other.key", "-out", d / "other.crt",
                "-addext", "subjectAltName=DNS:other.example")
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
                "-not_before", "20200101000000Z", "-not_after", "20200102000000Z",
                "-keyout", d / "expired.key", "-out", d / "expired.crt",
                "-addext", "subjectAltName=DNS:localhost")
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=nosan",
                "-keyout", d / "nosan.key", "-out", d / "nosan.crt")
        (d / "garbage.crt").write_text("-----BEGIN CERTIFICATE-----\nnot base64\n-----END CERTIFICATE-----\n")
        for name in ("good", "other", "expired", "nosan"):
            os.chmod(d / f"{name}.key", 0o600)
            os.chmod(d / f"{name}.crt", 0o644)
        os.chmod(d / "garbage.crt", 0o644)

    def path(self, name):
        return str(self.dir / name)


def values(cert="", key="", port="", plain=""):
    return {"MASTER_TLS_CERT_FILE": cert, "MASTER_TLS_KEY_FILE": key,
            "MASTER_TLS_PORT": port, "MASTER_PLAIN_HTTP": plain}


class PlanTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.f = Fixtures(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def refused(self, vals, fragment):
        with self.assertRaises(tls_config.TLSConfigError) as caught:
            tls_config.plan_listeners(vals, 8080)
        self.assertIn(fragment, str(caught.exception))
        self.assertNotIn("PRIVATE KEY", str(caught.exception))

    def test_no_tls_and_no_opt_in_refused(self):
        self.refused(values(), "No TLS certificate is configured")
        self.refused(values(plain="no"), "No TLS certificate is configured")

    def test_plain_http_only_with_explicit_opt_in(self):
        plan = tls_config.plan_listeners(values(plain="yes"), 8080)
        self.assertEqual([(s, p, c) for s, p, c, _ in plan], [("http", 8080, None)])

    def test_invalid_plain_value_refused(self):
        self.refused(values(plain="true"), "MASTER_PLAIN_HTTP must be yes or no")

    def test_partial_tls_refused(self):
        self.refused(values(cert=self.f.path("good.crt"), plain="yes"), "must be set together")
        self.refused(values(key=self.f.path("good.key"), plain="yes"), "must be set together")
        self.refused(values(port="8444", plain="yes"), "MASTER_TLS_PORT is set but")

    def test_valid_tls_only(self):
        plan = tls_config.plan_listeners(values(self.f.path("good.crt"), self.f.path("good.key")), 8080)
        self.assertEqual(len(plan), 1)
        scheme, port, context, summary = plan[0]
        self.assertEqual((scheme, port), ("https", 8444))
        self.assertEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)
        self.assertEqual(summary["names"], ["localhost", "127.0.0.1"])

    def test_migration_serves_both_on_distinct_ports(self):
        plan = tls_config.plan_listeners(
            values(self.f.path("good.crt"), self.f.path("good.key"), "9443", "yes"), 8080)
        self.assertEqual([(s, p) for s, p, _, _ in plan], [("https", 9443), ("http", 8080)])
        self.refused(values(self.f.path("good.crt"), self.f.path("good.key"), "8080", "yes"),
                     "must differ from MASTER_PORT")
        self.refused(values(self.f.path("good.crt"), self.f.path("good.key"), "70000"), "port number")

    def test_missing_files_refused(self):
        self.refused(values(self.f.path("absent.crt"), self.f.path("good.key")), "cannot be read")
        self.refused(values(self.f.path("good.crt"), self.f.path("absent.key")), "cannot be read")
        self.refused(values("relative.crt", self.f.path("good.key")), "absolute path")

    @unittest.skipIf(os.geteuid() == 0, "root reads mode-000 files")
    def test_unreadable_key_refused(self):
        key = self.f.dir / "unreadable.key"
        key.write_bytes((self.f.dir / "good.key").read_bytes())
        os.chmod(key, 0o000)
        try:
            self.refused(values(self.f.path("good.crt"), str(key)), "cannot be read")
        finally:
            os.chmod(key, 0o600)

    def test_unsafe_modes_and_links_refused(self):
        loose = self.f.dir / "loose.key"
        loose.write_bytes((self.f.dir / "good.key").read_bytes())
        os.chmod(loose, 0o644)
        self.refused(values(self.f.path("good.crt"), str(loose)), "readable by everyone")
        writable = self.f.dir / "writable.crt"
        writable.write_bytes((self.f.dir / "good.crt").read_bytes())
        os.chmod(writable, 0o664)
        self.refused(values(str(writable), self.f.path("good.key")), "writable by group or others")
        link = self.f.dir / "link.crt"
        if not link.exists():
            link.symlink_to(self.f.dir / "good.crt")
        self.refused(values(str(link), self.f.path("good.key")), "not a regular file")

    def test_mismatched_key_refused(self):
        self.refused(values(self.f.path("good.crt"), self.f.path("other.key")), "do not match")

    def test_invalid_expired_and_nameless_certificates_refused(self):
        self.refused(values(self.f.path("garbage.crt"), self.f.path("good.key")), "not a readable PEM")
        self.refused(values(self.f.path("expired.crt"), self.f.path("expired.key")), "expired")
        self.refused(values(self.f.path("nosan.crt"), self.f.path("nosan.key")), "no subjectAltName")

    def test_settings_read_config_and_environment_override(self):
        got = tls_config.settings({"MASTER_TLS_PORT": "8444", "MASTER_PLAIN_HTTP": "no"},
                                  {"INFRAGUARD_MASTER_PLAIN_HTTP": "yes"})
        self.assertEqual(got["MASTER_TLS_PORT"], "8444")
        self.assertEqual(got["MASTER_PLAIN_HTTP"], "yes")
        self.assertEqual(got["MASTER_TLS_CERT_FILE"], "")


class Ok(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


class LoopbackTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.f = Fixtures(cls.tmp.name)
        context = tls_config.server_context(cls.f.path("good.crt"), cls.f.path("good.key"))
        cls.server = tls_config.TLSHTTPServer(("127.0.0.1", 0), Ok, context)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def client(self, host="localhost", cafile=None, max_version=None):
        context = ssl.create_default_context(cafile=cafile or self.f.path("good.crt"))
        if max_version:
            context.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
            context.maximum_version = max_version
        connection = http.client.HTTPSConnection(host, self.port, context=context, timeout=5)
        connection.request("GET", "/")
        return connection.getresponse().status

    def test_verified_tls_request(self):
        self.assertEqual(self.client(), 200)
        self.assertEqual(self.client(host="127.0.0.1"), 200)

    def test_untrusted_client_trust_fails(self):
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.client(cafile=self.f.path("other.crt"))

    def test_alerting_probes_configured_tls_with_dns_only_certificate(self):
        cert, key = self.f.path("other.crt"), self.f.path("other.key")
        server = tls_config.TLSHTTPServer(
            ("127.0.0.1", 0), Ok, tls_config.server_context(cert, key))
        # A rejected peer can close the TLS socket before sending HTTP.
        error_handler = patch.object(server, "handle_error")
        error_handler.start()
        self.addCleanup(error_handler.stop)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = str(server.server_address[1])
        options = infraguard_alerts.receiver_health_options(
            "0.0.0.0", 8080, values(cert, key, port, plain="yes"))
        self.assertTrue(options["health_check"]())
        wrong_cert = infraguard_alerts.receiver_health_options(
            "0.0.0.0", 8080, values(self.f.path("good.crt"), key, port))
        self.assertFalse(wrong_cert["health_check"]())
        with patch.object(ssl, "VERIFY_X509_PARTIAL_CHAIN", None, create=True):
            self.assertTrue(options["health_check"]())
            self.assertFalse(wrong_cert["health_check"]())

    def test_alerting_legacy_listener_and_malformed_tls_configuration(self):
        self.assertEqual(infraguard_alerts.receiver_health_options("::", 8080, values(plain="yes")),
                         {"health_url": "http://[::1]:8080/api/v1/health"})
        options = infraguard_alerts.receiver_health_options(
            "0.0.0.0", 8080, values(cert=self.f.path("other.crt"), plain="yes"))
        self.assertFalse(options["health_check"]())

    def test_tls_1_1_client_refused(self):
        with self.assertRaises((ssl.SSLError, OSError)):
            self.client(max_version=ssl.TLSVersion.TLSv1_1)

    def test_plain_http_probe_does_not_stop_the_listener(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(b"POST /api/v1/messages HTTP/1.1\r\nHost: x\r\n\r\n")
            try:
                sock.recv(64)
            except OSError:
                pass
        self.assertEqual(self.client(), 200)


class ReceiverStartupTests(unittest.TestCase):
    """receiver.py as a process: refusal exits 2 before listening; a valid
    configuration serves the real handler over TLS."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.f = Fixtures(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def start(self, lines, http_port):
        state = Path(self.tmp.name) / f"state-{http_port}"
        state.mkdir()
        conf = Path(self.tmp.name) / f"master-{http_port}.conf"
        conf.write_text("\n".join([f"MASTER_STATE_DIR={state}", "MASTER_BIND_ADDRESS=127.0.0.1",
                                   f"MASTER_PORT={http_port}", *lines]) + "\n")
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONUNBUFFERED": "1",
               "PYTHONDONTWRITEBYTECODE": "1", "INFRAGUARD_MASTER_CONFIG_FILE": str(conf)}
        return subprocess.Popen([sys.executable, "-B", "-E", "-s", str(ROOT / "master" / "receiver.py")],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_refused_configuration_exits_2_without_listening(self):
        port = free_port()
        for lines, fragment in (([], "No TLS certificate is configured"),
                                ([f"MASTER_TLS_CERT_FILE={self.f.path('good.crt')}"], "must be set together"),
                                ([f"MASTER_TLS_CERT_FILE={self.f.path('good.crt')}",
                                  f"MASTER_TLS_KEY_FILE={self.f.path('other.key')}"], "do not match")):
            process = self.start(lines, port)
            _, err = process.communicate(timeout=30)
            self.assertEqual(process.returncode, 2, err)
            self.assertIn(fragment, err)
            self.assertNotIn("PRIVATE KEY", err)
            port = free_port()

    def test_tls_and_migration_listeners_serve_the_receiver(self):
        http_port, tls_port = free_port(), free_port()
        process = self.start([f"MASTER_TLS_CERT_FILE={self.f.path('good.crt')}",
                              f"MASTER_TLS_KEY_FILE={self.f.path('good.key')}",
                              f"MASTER_TLS_PORT={tls_port}", "MASTER_PLAIN_HTTP=yes"], http_port)
        try:
            lines = [process.stdout.readline() for _ in range(2)]
            self.assertIn(f"https://127.0.0.1:{tls_port}", lines[0])
            self.assertIn("names localhost, 127.0.0.1", lines[0])
            self.assertIn(f"http://127.0.0.1:{http_port}", lines[1])
            self.assertIn("lab or migration only", lines[1])
            context = ssl.create_default_context(cafile=self.f.path("good.crt"))
            for connection in (http.client.HTTPSConnection("localhost", tls_port, context=context, timeout=5),
                               http.client.HTTPConnection("127.0.0.1", http_port, timeout=5)):
                connection.request("POST", "/api/v1/messages", body=b"{not json",
                                   headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.status, 400)
                self.assertEqual(json.loads(response.read())["status"], "rejected")
        finally:
            process.terminate()
            process.communicate(timeout=30)

    def test_tls_only_closes_the_http_port(self):
        http_port, tls_port = free_port(), free_port()
        process = self.start([f"MASTER_TLS_CERT_FILE={self.f.path('good.crt')}",
                              f"MASTER_TLS_KEY_FILE={self.f.path('good.key')}",
                              f"MASTER_TLS_PORT={tls_port}", "MASTER_PLAIN_HTTP=no"], http_port)
        try:
            self.assertIn(f"https://127.0.0.1:{tls_port}", process.stdout.readline())
            time.sleep(0.2)
            with self.assertRaises(ConnectionRefusedError):
                socket.create_connection(("127.0.0.1", http_port), timeout=2).close()
        finally:
            process.terminate()
            process.communicate(timeout=30)


if __name__ == "__main__":
    unittest.main()
