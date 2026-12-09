"""Authenticated Master panel web layer (master/panel/app.py, auth.py).

Real panel servers on loopback with temporary credentials; a recording
Unix listener stands in for the operator API so the tests can prove what
reaches it (and that refused requests never connect).

    python3 -m unittest tests.test_panel_auth -v
"""

import http.client
import io
import json
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))
sys.path.insert(0, str(ROOT / "master" / "panel"))

import app as panel_app  # noqa: E402
import auth  # noqa: E402
import panel_gateway  # noqa: E402

ORIGIN = "http://panel.test:8443"
HOST = "panel.test:8443"
USER = "admin"
PASSWORD = "correct horse battery"
PREVIEW = "/api/v1/operator/domains/setup/preview"
DRAFT = json.dumps({"domain": "example.com", "include_www": True}).encode()
PREVIEW_ANSWER = {"api_version": "1", "valid": True,
                  "errors": {"domain": [], "schedules": [], "notifications": [], "review": []},
                  "next_runs": {}, "config": None, "target": None, "notifications": None}
FAST = {"n": 2 ** 10}       # test-only scrypt cost


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Upstream:
    """Records each request on a Unix socket and answers it as the
    operator API would: a preview result for POST, an empty list for GET."""

    def __init__(self, path):
        self.path = str(path)
        self.requests = []
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen(8)
        self.listener.settimeout(0.1)
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self.stopping.is_set():
            try:
                conn, _ = self.listener.accept()
            except OSError:
                continue
            with conn:
                try:
                    head, body = self._receive(conn)
                except (OSError, ValueError):
                    continue
                self.requests.append((head.decode(), body))
                answer = PREVIEW_ANSWER if head.startswith(b"POST") else {"api_version": "1",
                                                                          "domains": []}
                raw = json.dumps(answer).encode()
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                             b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(raw) + raw)

    @staticmethod
    def _receive(conn):
        conn.settimeout(2)
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                raise ValueError("request ended early")
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        length = re.search(rb"Content-Length: (\d+)", head)
        while length and len(body) < int(length.group(1)):
            chunk = conn.recv(65536)
            if not chunk:
                raise ValueError("body ended early")
            body += chunk
        return head, body

    def close(self):
        self.stopping.set()
        self.thread.join(timeout=5)
        self.listener.close()


class PanelCase(unittest.TestCase):
    """A running panel server (no TLS, loopback) per test."""

    body_deadline = panel_app.BODY_DEADLINE

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.upstream = Upstream(self.root / "operator.sock")
        self.addCleanup(self.upstream.close)
        self.clock = Clock()
        stored = auth.parse_hash(auth.hash_password(PASSWORD, **FAST))
        self.app = panel_app.PanelApp(
            ORIGIN, USER, stored, panel_gateway.PanelGateway(self.upstream.path, timeout=5),
            sessions=auth.SessionStore(idle_timeout=600, lifetime=3600, clock=self.clock),
            throttle=auth.LoginThrottle(per_client=3, overall=10, window=300, clock=self.clock),
            allow_http_origin=True, body_deadline=self.body_deadline)
        self.server = panel_app.PanelServer(("127.0.0.1", 0), self.app, None)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    # -- client helpers ----------------------------------------------------

    def call(self, method, path, body=None, headers=(), token=None):
        """(status, {lowercase name: [values]}, body bytes)."""
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            names = {name.lower() for name, _ in headers}
            sent = [] if "host" in names else [("Host", HOST)]
            sent += list(headers)
            if token is not None:
                sent.append(("Cookie", f"{panel_app.COOKIE}={token}"))
            connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for name, value in sent:
                connection.putheader(name, value)
            if body is not None and "content-length" not in names:
                connection.putheader("Content-Length", str(len(body)))
            connection.endheaders(body)
            response = connection.getresponse()
            grouped = {}
            for name, value in response.getheaders():
                grouped.setdefault(name.lower(), []).append(value)
            return response.status, grouped, response.read()
        finally:
            connection.close()

    def login(self, password=PASSWORD, username=USER, origin=ORIGIN, token=None):
        form = urlencode({"username": username, "password": password}).encode()
        headers = [("Content-Type", "application/x-www-form-urlencoded")]
        if origin is not None:
            headers.append(("Origin", origin))
        return self.call("POST", "/login", form, headers, token=token)

    def session(self):
        """(cookie token, CSRF token) for a fresh sign-in."""
        status, headers, _ = self.login()
        self.assertEqual(status, 303)
        token = re.match(rf"{re.escape(panel_app.COOKIE)}=([^;]+);", headers["set-cookie"][0])[1]
        status, _, page = self.call("GET", "/", token=token)
        self.assertEqual(status, 200)
        csrf = re.search(rb'<meta name="infraguard-csrf" content="([^"]+)">', page)[1].decode()
        return token, csrf

    def preview(self, token=None, csrf=None, origin=ORIGIN, body=DRAFT, extra=()):
        headers = [("Content-Type", "application/json")]
        if origin is not None:
            headers.append(("Origin", origin))
        if csrf is not None:
            headers.append((panel_app.CSRF_HEADER, csrf))
        return self.call("POST", PREVIEW, body, headers + list(extra), token=token)

    def refused_without_body(self, headers, expect, path=PREVIEW):
        """Sends a POST's headers but no body: an answer that arrives
        anyway proves the body was not waited for."""
        raw = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        try:
            lines = [f"POST {path} HTTP/1.1", f"Host: {HOST}", "Content-Type: application/json",
                     "Content-Length: 200", *[f"{n}: {v}" for n, v in headers], "", ""]
            raw.sendall("\r\n".join(lines).encode())
            started = time.monotonic()
            answer = raw.recv(65536)
            self.assertLess(time.monotonic() - started, 2)
            self.assertTrue(answer.startswith(f"HTTP/1.0 {expect} ".encode()), answer[:80])
        finally:
            raw.close()
        self.assertEqual(self.upstream.requests, [])


# ----------------------------------------------------------------------
# auth.py units
# ----------------------------------------------------------------------

class PasswordHashes(unittest.TestCase):

    def test_round_trip_and_wrong_password(self):
        stored = auth.parse_hash(auth.hash_password(PASSWORD, **FAST))
        self.assertTrue(auth.verify_password(PASSWORD, stored))
        self.assertFalse(auth.verify_password(PASSWORD + "x", stored))
        self.assertFalse(auth.verify_password("x" * 5000, stored))
        self.assertFalse(auth.verify_password(None, stored))

    def test_default_cost_and_unique_salts(self):
        first, second = auth.hash_password(PASSWORD), auth.hash_password(PASSWORD)
        self.assertTrue(first.startswith("scrypt$32768$8$1$"))
        self.assertNotEqual(first, second)

    def test_bad_hashes_and_passwords_refused(self):
        good = auth.hash_password(PASSWORD, **FAST).split("$")
        for bad in ("", "plain", "bcrypt$1$2$3$4$5", "$".join(good[:5]),
                    "$".join([good[0], "1000", *good[2:]]),          # n not a power of two
                    "$".join([good[0], str(2 ** 24), *good[2:]]),    # too much memory
                    "$".join([*good[:4], "AA", good[5]])):            # short salt
            with self.assertRaises(ValueError, msg=bad):
                auth.parse_hash(bad)
        with self.assertRaises(ValueError):
            auth.hash_password("short")


class CredentialsFile(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "panel-credentials.json"

    def test_written_owner_only_and_loaded(self):
        auth.write_credentials(self.path, USER, PASSWORD, **FAST)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(PASSWORD, self.path.read_text())
        username, stored = auth.load_credentials(self.path)
        self.assertEqual(username, USER)
        self.assertTrue(auth.verify_password(PASSWORD, stored))

    def test_readable_by_others_refused(self):
        auth.write_credentials(self.path, USER, PASSWORD, **FAST)
        self.path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "accessible to others"):
            auth.load_credentials(self.path)

    def test_plaintext_password_refused(self):
        self.path.write_text(json.dumps({"username": USER, "password": PASSWORD}))
        self.path.chmod(0o600)
        with self.assertRaises(ValueError):
            auth.load_credentials(self.path)

    def test_hash_password_command_reads_stdin(self):
        with patch.object(sys, "stdin", io.StringIO(PASSWORD + "\n")), \
                patch.object(sys, "stdout", io.StringIO()):
            code = panel_app.main(["hash-password", "--credentials", str(self.path)])
        self.assertEqual(code, 0)
        self.assertTrue(auth.verify_password(PASSWORD, auth.load_credentials(self.path)[1]))


class Sessions(unittest.TestCase):

    def setUp(self):
        self.clock = Clock()
        self.store = auth.SessionStore(max_sessions=3, idle_timeout=60, lifetime=300,
                                       clock=self.clock)

    def test_idle_and_absolute_expiry(self):
        token, _ = self.store.create(USER)
        self.clock.now += 59
        self.assertIsNotNone(self.store.get(token))       # refreshes last use
        self.clock.now += 59
        self.assertIsNotNone(self.store.get(token))
        self.clock.now += 60
        self.assertIsNone(self.store.get(token))          # idle
        token, _ = self.store.create(USER)
        for _ in range(6):
            self.clock.now += 50
            self.store.get(token)
        self.assertIsNone(self.store.get(token))          # past its lifetime

    def test_bounded_least_recently_used_first(self):
        tokens = [self.store.create(USER)[0] for _ in range(3)]
        self.store.get(tokens[0])
        newest, _ = self.store.create(USER)
        self.assertEqual(len(self.store), 3)
        self.assertIsNone(self.store.get(tokens[1]))
        for token in (tokens[0], tokens[2], newest):
            self.assertIsNotNone(self.store.get(token))

    def test_rotation_revoke_and_malformed(self):
        old, first = self.store.create(USER)
        new, second = self.store.create(USER, replacing=old)
        self.assertNotEqual(old, new)
        self.assertNotEqual(first.csrf, second.csrf)
        self.assertIsNone(self.store.get(old))
        self.store.revoke(new)
        self.assertIsNone(self.store.get(new))
        for bad in (None, "", "x" * 43 + "!", "a" * 44, new.upper()[:42]):
            self.assertIsNone(self.store.get(bad))

    def test_csrf_comparison(self):
        _, session = self.store.create(USER)
        self.assertTrue(session.csrf_matches(session.csrf))
        for bad in (None, "", session.csrf[:-1], session.csrf + "a", "é" * 43):
            self.assertFalse(session.csrf_matches(bad))


class Throttle(unittest.TestCase):

    def test_per_client_then_overall_then_window(self):
        clock = Clock()
        throttle = auth.LoginThrottle(per_client=2, overall=3, window=100, clock=clock)
        throttle.failure("a")
        self.assertEqual(throttle.retry_after("a"), 0)
        throttle.failure("a")
        self.assertEqual(throttle.retry_after("a"), 100)
        self.assertEqual(throttle.retry_after("b"), 0)
        throttle.failure("b")
        self.assertGreater(throttle.retry_after("c"), 0)   # overall limit reached
        clock.now += 100
        self.assertEqual(throttle.retry_after("a"), 0)
        self.assertEqual(throttle.retry_after("c"), 0)

    def test_success_clears_client_and_memory_is_bounded(self):
        clock = Clock()
        throttle = auth.LoginThrottle(per_client=1, overall=1000, max_clients=4, clock=clock)
        throttle.failure("a")
        throttle.success("a")
        self.assertEqual(throttle.retry_after("a"), 0)
        for n in range(50):
            throttle.failure(f"10.0.0.{n}")
        self.assertLessEqual(len(throttle._clients), 4)


# ----------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------

class Configuration(unittest.TestCase):

    def write(self, data):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "panel.json"
        path.write_text(json.dumps(data))
        return path

    def base(self, **extra):
        return {"origin": "https://master.example:8443", "credentials": "/x",
                "tls_cert": "/c", "tls_key": "/k", **extra}

    def test_defaults_are_loopback(self):
        config = panel_app.load_config(self.write(self.base()))
        self.assertEqual((config["listen"], config["port"]), ("127.0.0.1", 8443))

    def test_refused_settings(self):
        for data in (self.base(password=PASSWORD), self.base(password_hash="scrypt$..."),
                     self.base(origin="http://master.example:8443"),
                     {k: v for k, v in self.base().items() if k != "tls_cert"},
                     self.base(port=0), self.base(idle_timeout=5)):
            with self.assertRaises(ValueError, msg=data):
                panel_app.load_config(self.write(data))

    def test_origin_forms(self):
        self.assertEqual(panel_app.parse_origin("https://m.example"), ("https://m.example",
                                                                       "m.example"))
        for bad in ("https://m.example/", "https://m.example:443", "https://M.example",
                    "https://u@m.example", "ftp://m.example", "https://m.example?x",
                    "https://m.example:99999"):
            with self.assertRaises(ValueError, msg=bad):
                panel_app.parse_origin(bad)

    def test_plain_http_only_on_loopback(self):
        with self.assertRaisesRegex(ValueError, "loopback"):
            panel_app.PanelServer(("0.0.0.0", 0), None, None)


# ----------------------------------------------------------------------
# HTTP: sessions, sign-in and sign-out
# ----------------------------------------------------------------------

class SignIn(PanelCase):

    def test_unauthenticated_requests(self):
        status, headers, _ = self.call("GET", "/")
        self.assertEqual((status, headers["location"]), (303, ["/login"]))
        self.assertEqual(self.call("GET", "/panel.js")[0], 303)
        status, _, body = self.call("GET", "/api/v1/operator/domains")
        self.assertEqual((status, json.loads(body)["error"]["code"]), (401, "unauthenticated"))
        self.assertEqual(self.call("GET", "/login")[0], 200)
        self.assertEqual(self.call("GET", "/panel.css")[0], 200)
        self.assertEqual(self.upstream.requests, [])

    def test_cookie_attributes_and_rotation(self):
        status, headers, _ = self.login()
        self.assertEqual((status, headers["location"]), (303, ["/"]))
        cookie = headers["set-cookie"][0]
        self.assertTrue(cookie.startswith(panel_app.COOKIE + "="))
        for attribute in ("Path=/", "Secure", "HttpOnly", "SameSite=Strict"):
            self.assertIn(attribute, cookie.split("; "))
        self.assertNotIn("Domain", cookie)
        old = re.match(r"[^=]+=([^;]+);", cookie)[1]
        status, headers, _ = self.login(token=old)
        new = re.match(r"[^=]+=([^;]+);", headers["set-cookie"][0])[1]
        self.assertNotEqual(old, new)
        self.assertEqual(self.call("GET", "/", token=old)[0], 303)
        self.assertEqual(self.call("GET", "/", token=new)[0], 200)

    def test_failures_are_generic_and_throttled(self):
        for _ in range(3):
            status, headers, page = self.login(password="wrong password!")
            self.assertEqual(status, 401)
            self.assertNotIn("set-cookie", headers)
            self.assertIn(b"Sign-in failed.", page)
        status, _, page = self.login(username="root")
        self.assertEqual(status, 429)
        status, headers, _ = self.login()                   # even the right password
        self.assertEqual(status, 429)
        self.assertEqual(headers["retry-after"], ["300"])
        self.clock.now += 300
        self.assertEqual(self.login()[0], 303)

    def test_cross_origin_sign_in_refused(self):
        for origin in (None, "null", "https://evil.example", "http://panel.test:8443/"):
            self.assertEqual(self.login(origin=origin)[0], 403, origin)
        form = urlencode({"username": USER, "password": PASSWORD}).encode()
        status, _, _ = self.call("POST", "/login", form, [
            ("Content-Type", "application/x-www-form-urlencoded"), ("Origin", ORIGIN),
            ("Sec-Fetch-Site", "cross-site")])
        self.assertEqual(status, 403)

    def test_referrer_policy_keeps_form_origin(self):
        """no-referrer makes browsers send "Origin: null" on form POSTs,
        which the exact-origin check refuses, so sign-in breaks in a real
        browser. same-origin keeps Origin on our forms and still sends no
        referrer to other sites. Every response kind must carry it."""
        def policy(headers):
            return headers["referrer-policy"]
        self.assertEqual(policy(self.call("GET", "/login")[1]), ["same-origin"])
        self.assertEqual(policy(self.call("GET", "/")[1]), ["same-origin"])            # 303
        self.assertEqual(policy(self.login(password="wrong password!")[1]), ["same-origin"])
        self.assertEqual(policy(self.login(origin="null")[1]), ["same-origin"])        # 403
        token, csrf = self.session()
        for path in ("/", "/domain-setup-client.js", "/api/v1/operator/domains", "/missing"):
            status, headers, _ = self.call("GET", path, token=token)
            self.assertEqual(policy(headers), ["same-origin"], (path, status))
        form = [("Content-Type", "application/x-www-form-urlencoded"), ("Origin", "null")]
        body = urlencode({"csrf_token": csrf}).encode()
        status, headers, _ = self.call("POST", "/logout", body, form, token=token)
        self.assertEqual((status, policy(headers)), (403, ["same-origin"]))
        self.assertEqual(self.call("GET", "/", token=token)[0], 200)        # still signed in
        self.assertNotIn(b"no-referrer", self.call("GET", "/login")[2])

    def test_wrong_host_refused(self):
        token, _ = self.session()
        status, _, _ = self.call("GET", "/", headers=[("Host", "attacker.example")], token=token)
        self.assertEqual(status, 400)

    def test_idle_session_expires(self):
        token, _ = self.session()
        self.clock.now += 601
        status, headers, _ = self.call("GET", "/api/v1/operator/domains", token=token)
        self.assertEqual(status, 401)
        status, headers, _ = self.call("GET", "/", token=token)
        self.assertEqual(status, 303)
        self.assertIn("Max-Age=0", headers["set-cookie"][0])

    def test_malformed_form_content_length_refused(self):
        """Non-ASCII digits ("²" passes str.isdigit but not int), signs,
        blanks and oversized values all get a 400, never a crash."""
        for value in ("²", "1²", "-1", "+1", "1e3", "", "1234567890"):
            raw = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            try:
                lines = ["POST /login HTTP/1.1", f"Host: {HOST}", f"Origin: {ORIGIN}",
                         "Content-Type: application/x-www-form-urlencoded",
                         f"Content-Length: {value}", "", ""]
                raw.sendall("\r\n".join(lines).encode("latin-1"))
                answer = raw.recv(65536)
            finally:
                raw.close()
            self.assertTrue(answer.startswith(b"HTTP/1.0 400 "), (value, answer[:80]))
        self.assertEqual(self.login()[0], 303)              # server still healthy

    def test_logout_needs_csrf_then_ends_session(self):
        token, csrf = self.session()
        form = [("Content-Type", "application/x-www-form-urlencoded"), ("Origin", ORIGIN)]
        status, _, _ = self.call("POST", "/logout", b"csrf_token=nope", form, token=token)
        self.assertEqual(status, 403)
        self.assertEqual(self.call("GET", "/", token=token)[0], 200)
        body = urlencode({"csrf_token": csrf}).encode()
        status, headers, _ = self.call("POST", "/logout", body, form, token=token)
        self.assertEqual((status, headers["location"]), (303, ["/login"]))
        self.assertIn("Max-Age=0", headers["set-cookie"][0])
        self.assertEqual(self.call("GET", "/api/v1/operator/domains", token=token)[0], 401)

    def test_page_and_reads_after_sign_in(self):
        token, csrf = self.session()
        status, headers, page = self.call("GET", "/", token=token)
        self.assertIn(b'action="/logout"', page)
        self.assertIn(csrf.encode(), page)
        self.assertEqual(headers["cache-control"], ["no-store"])
        self.assertIn("frame-ancestors 'none'", headers["content-security-policy"][0])
        self.assertEqual(self.call("GET", "/domain-setup-client.js", token=token)[0], 200)
        self.assertEqual(self.call("GET", "/../auth.py", token=token)[0], 404)
        status, headers, body = self.call("GET", "/api/v1/operator/domains", token=token)
        self.assertEqual((status, json.loads(body)), (200, {"api_version": "1", "domains": []}))
        self.assertEqual(headers["x-content-type-options"], ["nosniff"])
        request = self.upstream.requests[0][0]
        self.assertTrue(request.startswith("GET /api/v1/operator/domains HTTP/1.1"))
        self.assertNotIn("Cookie", request)


# ----------------------------------------------------------------------
# HTTP: the preview POST
# ----------------------------------------------------------------------

class Preview(PanelCase):

    def test_valid_authenticated_preview(self):
        token, csrf = self.session()
        status, headers, body = self.preview(token, csrf)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body), PREVIEW_ANSWER)
        self.assertEqual(headers["cache-control"], ["no-store"])
        self.assertEqual(len(self.upstream.requests), 1)
        head, sent = self.upstream.requests[0]
        self.assertTrue(head.startswith(f"POST {PREVIEW} HTTP/1.1"))
        self.assertEqual(sent, DRAFT)
        for secret in (token, csrf, "Cookie", panel_app.CSRF_HEADER, "Origin"):
            self.assertNotIn(secret, head)

    def test_unauthenticated_preview_refused_before_body(self):
        self.refused_without_body([("Origin", ORIGIN)], 401)
        self.refused_without_body([("Origin", ORIGIN), ("X-CSRF-Token", "x" * 43),
                                   ("Cookie", f"{panel_app.COOKIE}={'a' * 43}")], 401)

    def test_cross_origin_preview_refused_before_body(self):
        token, csrf = self.session()
        cookie = ("Cookie", f"{panel_app.COOKIE}={token}")
        csrf_header = (panel_app.CSRF_HEADER, csrf)
        for extra in ([], [("Origin", "https://evil.example")], [("Origin", "null")],
                      [("Origin", ORIGIN), ("Origin", ORIGIN)],
                      [("Origin", ORIGIN), ("Sec-Fetch-Site", "same-site")]):
            with self.subTest(extra=extra):
                self.refused_without_body([cookie, csrf_header, *extra], 403)

    def test_csrf_failures_refused_before_body(self):
        token, csrf = self.session()
        _, other_csrf = self.session()
        base = [("Cookie", f"{panel_app.COOKIE}={token}"), ("Origin", ORIGIN)]
        for extra in ([], [(panel_app.CSRF_HEADER, "")], [(panel_app.CSRF_HEADER, csrf[:-1])],
                      [(panel_app.CSRF_HEADER, other_csrf)],
                      [(panel_app.CSRF_HEADER, csrf), (panel_app.CSRF_HEADER, csrf)]):
            with self.subTest(extra=extra):
                self.refused_without_body([*base, *extra], 403)
        status, _, body = self.preview(token, csrf=None)
        self.assertEqual((status, json.loads(body)["error"]["code"]), (403, "csrf_failed"))
        self.assertEqual(self.upstream.requests, [])

    def test_csrf_token_does_not_survive_rotation(self):
        old_token, old_csrf = self.session()
        status, headers, _ = self.login(token=old_token)
        new_token = re.match(r"[^=]+=([^;]+);", headers["set-cookie"][0])[1]
        self.assertEqual(self.preview(new_token, old_csrf)[0], 403)
        self.assertEqual(self.preview(old_token, old_csrf)[0], 401)
        self.assertEqual(self.upstream.requests, [])

    def test_gateway_rules_still_apply_after_authentication(self):
        token, csrf = self.session()
        status, _, _ = self.preview(token, csrf, body=b"x" * 20000)
        self.assertEqual(status, 413)
        status, _, _ = self.call("POST", "/api/v1/operator/domains", b"{}",
                                 [("Origin", ORIGIN), ("Content-Type", "application/json")],
                                 token=token)
        self.assertEqual(status, 405)
        self.assertEqual(self.upstream.requests, [])



class OnboardingSecurity(PanelCase):
    def test_authorized_post_forwards_body_without_cookies_or_csrf(self):
        token, csrf = self.session()
        route = '/api/v1/operator/onboarding/sessions'
        body = b'{"os":"ubuntu","time_sync":"existing","replace":false}'
        status, _, _ = self.call('POST', route, body,
            [('Origin', ORIGIN), ('Sec-Fetch-Site', 'same-origin'), ('Content-Type', 'application/json'),
             (panel_app.CSRF_HEADER, csrf)], token=token)
        # The fixture returns a preview-shaped response, so the gateway
        # refuses the upstream answer after forwarding the valid request.
        self.assertEqual(status, 502)
        head, sent = self.upstream.requests[0]
        self.assertEqual(sent, body)
        for value in (token, csrf, 'Cookie', panel_app.CSRF_HEADER, 'Origin'):
            self.assertNotIn(value, head)

    def test_create_and_cancel_require_session_origin_and_csrf_before_body(self):
        from uuid import uuid4
        paths = ['/api/v1/operator/onboarding/sessions',
                 '/api/v1/operator/onboarding/sessions/' + str(uuid4()) + '/cancel']
        for path in paths:
            self.refused_without_body([('Origin', ORIGIN)], 401, path)
            token, csrf = self.session()
            cookie = ('Cookie', f'{panel_app.COOKIE}={token}')
            self.refused_without_body([cookie, ('Origin', 'https://evil.example'),
                                       (panel_app.CSRF_HEADER, csrf)], 403, path)
            self.refused_without_body([cookie, ('Origin', ORIGIN)], 403, path)
            self.refused_without_body([cookie, ('Origin', ORIGIN), ('Sec-Fetch-Site', 'same-site'),
                                       (panel_app.CSRF_HEADER, csrf)], 403, path)


class TelegramSettingsSecurity(PanelCase):
    PREFIX = '/api/v1/operator/alerting/telegram/'
    KINDS = ('credentials', 'enabled', 'test', 'clear')

    def test_authorized_post_forwards_body_without_cookies_or_csrf(self):
        token, csrf = self.session()
        body = b'{"revision":0,"bot_token":"123456789:' + b'S' * 35 + b'","chat_id":"-1009998887776"}'
        status, _, _ = self.call('POST', self.PREFIX + 'credentials', body,
            [('Origin', ORIGIN), ('Sec-Fetch-Site', 'same-origin'), ('Content-Type', 'application/json'),
             (panel_app.CSRF_HEADER, csrf)], token=token)
        # The fixture's upstream answers a preview shape, which the gateway refuses after forwarding.
        self.assertEqual(status, 502)
        head, sent = self.upstream.requests[0]
        self.assertEqual(sent, body)
        for value in (token, csrf, 'Cookie', panel_app.CSRF_HEADER, 'Origin'):
            self.assertNotIn(value, head)

    def test_every_write_requires_session_origin_and_csrf_before_the_body(self):
        for kind in self.KINDS:
            path = self.PREFIX + kind
            with self.subTest(kind=kind):
                self.refused_without_body([('Origin', ORIGIN)], 401, path)
                token, csrf = self.session()
                cookie = ('Cookie', f'{panel_app.COOKIE}={token}')
                self.refused_without_body([cookie, ('Origin', 'https://evil.example'),
                                           (panel_app.CSRF_HEADER, csrf)], 403, path)
                self.refused_without_body([cookie, ('Origin', ORIGIN)], 403, path)
                self.refused_without_body([cookie, ('Origin', ORIGIN), ('Sec-Fetch-Site', 'same-site'),
                                           (panel_app.CSRF_HEADER, csrf)], 403, path)
        self.assertEqual(self.upstream.requests, [])

    def test_unknown_telegram_routes_and_oversized_bodies_are_refused(self):
        token, csrf = self.session()
        headers = [('Origin', ORIGIN), ('Sec-Fetch-Site', 'same-origin'),
                   ('Content-Type', 'application/json'), (panel_app.CSRF_HEADER, csrf)]
        status, _, _ = self.call('POST', self.PREFIX + 'rotate', b'{}', headers, token=token)
        self.assertEqual(status, 405)
        status, _, _ = self.call('POST', self.PREFIX + 'credentials', b'x' * 5000, headers, token=token)
        self.assertEqual(status, 413)
        self.assertEqual(self.upstream.requests, [])


class ReadDeadline(PanelCase):

    body_deadline = 0.6

    def test_trickled_body_hits_the_overall_deadline(self):
        """One byte every 0.15 s keeps each receive well inside the 10 s
        per-receive timeout; only the overall deadline can stop it."""
        token, csrf = self.session()
        raw = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        try:
            raw.sendall("\r\n".join([
                f"POST {PREVIEW} HTTP/1.1", f"Host: {HOST}", f"Origin: {ORIGIN}",
                f"Cookie: {panel_app.COOKIE}={token}", f"{panel_app.CSRF_HEADER}: {csrf}",
                "Content-Type: application/json", f"Content-Length: {len(DRAFT)}", "", ""
            ]).encode())
            started = time.monotonic()
            raw.setblocking(False)
            answer = b""
            for byte in DRAFT:
                try:
                    answer += raw.recv(65536)
                except BlockingIOError:
                    pass
                if answer:
                    break
                try:
                    raw.send(bytes([byte]))
                except OSError:
                    break
                time.sleep(0.15)
            raw.settimeout(5)
            while b"\r\n\r\n" not in answer:
                chunk = raw.recv(65536)
                if not chunk:
                    break
                answer += chunk
            elapsed = time.monotonic() - started
        finally:
            raw.close()
        self.assertTrue(answer.startswith(b"HTTP/1.0 408 "), answer[:80])
        self.assertLess(elapsed, 2.0)
        self.assertGreaterEqual(elapsed, 0.5)
        self.assertEqual(self.upstream.requests, [])

    def test_body_within_deadline_is_forwarded(self):
        token, csrf = self.session()
        self.assertEqual(self.preview(token, csrf)[0], 200)


# ----------------------------------------------------------------------
# TLS
# ----------------------------------------------------------------------

@unittest.skipUnless(shutil.which("openssl"), "openssl is needed to make a test certificate")
class OverTLS(unittest.TestCase):

    def test_sign_in_and_preview_over_https(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        cert, key = root / "cert.pem", root / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                        "-keyout", str(key), "-out", str(cert)],
                       check=True, capture_output=True, timeout=60)
        upstream = Upstream(root / "operator.sock")
        self.addCleanup(upstream.close)
        credentials = root / "credentials.json"
        auth.write_credentials(credentials, USER, PASSWORD, **FAST)
        config_path = root / "panel.json"
        config_path.write_text(json.dumps({
            "origin": "https://localhost:18443", "credentials": str(credentials),
            "tls_cert": str(cert), "tls_key": str(key), "listen": "127.0.0.1", "port": 18443,
            "operator_socket": str(upstream.path)}))
        config = panel_app.load_config(config_path)
        config["port"] = 0
        server = panel_app.build_server(config, panel_app.tls_context(cert, key))
        server.app.origin, server.app.host = "https://localhost:18443", "localhost:18443"
        server.app.gateway.origins = frozenset({server.app.origin})
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        client = ssl.create_default_context(cafile=str(cert))

        def call(method, path, body=None, headers=()):
            connection = http.client.HTTPSConnection("localhost", port, context=client, timeout=10)
            try:
                connection.request(method, path, body,
                                   {"Host": "localhost:18443", **dict(headers)})
                response = connection.getresponse()
                return response.status, response.getheader("Set-Cookie"), response.read()
            finally:
                connection.close()

        form = urlencode({"username": USER, "password": PASSWORD})
        status, cookie, _ = call("POST", "/login", form, {
            "Origin": "https://localhost:18443",
            "Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 303)
        pair = cookie.split(";")[0]
        status, _, page = call("GET", "/", headers={"Cookie": pair})
        csrf = re.search(rb'name="infraguard-csrf" content="([^"]+)"', page)[1].decode()
        status, _, body = call("POST", PREVIEW, DRAFT, {
            "Cookie": pair, "Origin": "https://localhost:18443",
            "Content-Type": "application/json", panel_app.CSRF_HEADER: csrf})
        self.assertEqual((status, json.loads(body)["valid"]), (200, True))

        # A plain-HTTP or silent client never blocks other connections.
        silent = socket.create_connection(("127.0.0.1", port))
        self.addCleanup(silent.close)
        self.assertEqual(call("GET", "/login")[0], 200)


if __name__ == "__main__":
    unittest.main()
