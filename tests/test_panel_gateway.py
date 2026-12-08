"""Master panel gateway (master/panel_gateway.py) against a real operator API.

A real operator server on a temporary Unix socket answers from the
operator fixtures (Agents, incidents) plus domain state written by the
real Bash backend from tests/fixtures/panel_domains.json. Fake upstream
listeners cover timeouts, invalid answers and "no connection made".

    python3 -m unittest tests.test_panel_gateway -v

Local browser harness (loopback only, no authentication, fixture data):

    python3 -m tests.test_panel_gateway --serve [--port 8765]

It serves master/panel/static/ and the gateway on the same origin, so the
panel's live client can be opened at http://127.0.0.1:PORT/.
"""

import argparse
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))
sys.path.insert(0, str(ROOT / "tests"))

import operator_api  # noqa: E402
import operator_onboarding  # noqa: E402
import operator_fixtures as fx  # noqa: E402
import operator_view  # noqa: E402
import panel_gateway  # noqa: E402
from operator_view import encode_cursor  # noqa: E402

BACKEND = ROOT / "master" / "domain-backend.sh"
FIXTURE = ROOT / "tests" / "fixtures" / "panel_domains.json"
STATIC = ROOT / "master" / "panel" / "static"
PREFIX = "/api/v1/operator"
DOMAIN = "vivekshyamm.com"


def build_state(root):
    """Operator fixtures plus the panel's domain fixture, applied by the
    real backend. Returns the Master state directory."""
    state = fx.build(Path(root))
    fixture = json.loads(FIXTURE.read_text())
    for item in fixture["applies"]:
        result = subprocess.run(
            [str(BACKEND), "apply"], input=json.dumps(item), capture_output=True, text=True,
            timeout=60, check=False,
            env={**os.environ, "INFRAGUARD_MASTER_STATE_DIR": str(state)})
        if result.returncode:
            raise RuntimeError(f"backend apply failed: {result.stderr.strip()}")
    return state


@contextmanager
def operator_server(socket_path, state):
    """A real operator API on socket_path with the fixtures' clock."""
    clock = patch.object(operator_view.time, "time", return_value=fx.NOW)
    clock.start()
    server = operator_api.OperatorServer(str(socket_path), state)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        clock.stop()


class FakeUpstream:
    """A Unix listener that counts connections and answers with `reply`
    (bytes, or None to stay silent until closed)."""

    def __init__(self, path, reply=None):
        self.path = str(path)
        self.reply = reply
        self.connections = 0
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen(8)
        self.listener.settimeout(0.2)
        self.stopping = threading.Event()
        self.open = []
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self.stopping.is_set():
            try:
                conn, _ = self.listener.accept()
            except (socket.timeout, OSError):
                continue
            self.connections += 1
            self.open.append(conn)
            if self.reply is not None:
                try:
                    conn.settimeout(2)
                    conn.recv(65536)
                    conn.sendall(self.reply)
                except OSError:
                    pass
                conn.close()

    def close(self):
        self.stopping.set()
        self.thread.join(timeout=5)
        for conn in self.open:
            conn.close()
        self.listener.close()


def http_reply(status, body, content_type="application/json", extra=b""):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return (f"HTTP/1.1 {status} X\r\nContent-Type: {content_type}\r\n"
            f"Content-Length: {len(data)}\r\nConnection: close\r\n").encode() + extra + b"\r\n" + data


class GatewayTestCase(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        cls.state = build_state(cls.root / "master")

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def setUp(self):
        self.socket_path = self.root / f"op-{self._testMethodName[:40]}.sock"
        context = operator_server(self.socket_path, self.state)
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.gateway = panel_gateway.PanelGateway(self.socket_path, timeout=10)

    def via_gateway(self, target, method="GET", headers=None):
        status, response_headers, data = self.gateway.handle(method, target, headers)
        names = dict(response_headers)
        self.assertEqual(names["Cache-Control"], "no-store")
        self.assertEqual(names["Content-Type"], "application/json")
        self.assertEqual(int(names["Content-Length"]), len(data))
        return status, json.loads(data)

    def direct(self, target):
        """The operator API's own answer, for parity."""
        return operator_api.route(operator_view.OperatorView(self.state), target)



class OnboardingGatewayTests(GatewayTestCase):
    def test_real_create_get_cancel_and_no_secret_on_reads(self):
        config = self.root / 'onboarding.conf'
        config.write_text('AGENT_ENDPOINT=https://master.example:8444\n'
            'AGENT_PACKAGE_URL=https://packages.example/release\nAGENT_VERSION=0.3.14\n'
            'AGENT_ARCHIVE_SHA256=' + 'a' * 64 + '\nAGENT_BOOTSTRAP_SHA256=' + 'b' * 64 +
            '\nAGENT_MASTER_PIN_SHA256=YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE=\n')
        config.chmod(0o644)
        (Path(self.state) / 'alerts/audit').mkdir(parents=True, exist_ok=True)
        origin = 'https://panel.example'
        self.gateway.origins = frozenset({origin})
        raw = json.dumps({'os': 'ubuntu', 'time_sync': 'existing', 'replace': False}).encode()
        headers = [('Origin', origin), ('Sec-Fetch-Site', 'same-origin'),
                   ('Content-Type', 'application/json'), ('Content-Length', str(len(raw)))]
        with patch.object(operator_onboarding, 'CONFIG_PATH', config), \
             patch.object(operator_onboarding, 'CONFIG_OWNER_UID', os.getuid()):
            status, response_headers, data = self.gateway.handle('POST', panel_gateway.ONBOARDING_PATH,
                                                                  headers, read_body=lambda n: raw[:n])
            self.assertEqual(status, 201, data)
            self.assertEqual(dict(response_headers)['Cache-Control'], 'no-store')
            created = json.loads(data)
            token, sid = created['token'], created['session_id']
            status, _, data = self.gateway.handle('GET', panel_gateway.ONBOARDING_PATH + '/' + sid)
            self.assertEqual(status, 200, data)
            self.assertNotIn(token.encode(), data)
            self.assertEqual(json.loads(data)['os'], 'ubuntu')
            status, _, data = self.gateway.handle('POST', panel_gateway.ONBOARDING_PATH + '/' + sid + '/cancel',
                [('Origin', origin), ('Content-Type', 'application/json'), ('Content-Length', '2')],
                read_body=lambda n: b'{}'[:n])
            self.assertEqual(status, 200, data)
            self.assertNotIn(token.encode(), data)

    def test_onboarding_rejects_invalid_paths_headers_and_oversize_before_read(self):
        self.gateway.origins = frozenset({'https://panel.example'})
        reads = []
        good = [('Origin', 'https://panel.example'), ('Content-Type', 'application/json'), ('Content-Length', '2')]
        for path, headers in [(panel_gateway.ONBOARDING_PATH + '?x=1', good),
                              (panel_gateway.ONBOARDING_PATH + '#fragment', good),
                              (panel_gateway.ONBOARDING_PATH, [('Origin', 'https://evil'), *good[1:]]),
                              (panel_gateway.ONBOARDING_PATH, [*good[:-1], ('Content-Length', '1025')]),
                              (panel_gateway.ONBOARDING_PATH + '/invalid/cancel', good)]:
            with self.subTest(path=path, headers=headers):
                status, _, _ = self.gateway.handle('POST', path, headers, lambda n: reads.append(n) or b'{}')
                self.assertGreaterEqual(status, 400)
        self.assertEqual(reads, [])

    def test_onboarding_response_rejects_secret_fields_and_bad_shapes(self):
        sid = str(__import__('uuid').uuid4())
        body = {'api_version': '1', 'session_id': sid, 'state': 'cancelled', 'token': 'should-not-leak'}
        self.assertIsNone(panel_gateway._onboarding_answer(200, body, 'cancel'))
        self.assertIsNone(panel_gateway._onboarding_answer(201, {'api_version': '1', 'token': 'x'}, 'create'))
        error = {'api_version': '1', 'error': {'code': 'session_active', 'message': 'secret should not leak'}}
        self.assertNotIn('secret', json.dumps(panel_gateway._onboarding_answer(409, error, 'create')))
        snapshot = dict.fromkeys(('claim', 'install', 'enrolled_at', 'first_heartbeat_at', 'liveness', 'failure'))
        snapshot.update(api_version='1', session_id=sid, state='issued', expires_at=42,
                        time_sync='existing', os='almalinux-10.2')
        self.assertEqual(panel_gateway._onboarding_answer(200, snapshot, 'get')['os'], 'almalinux')
        self.assertIsNone(panel_gateway._onboarding_answer(200, {**snapshot, 'os': 'unknown'}, 'get'))


class Routes(GatewayTestCase):

    def test_all_six_routes_match_the_operator_api(self):
        targets = [
            f"{PREFIX}/agents?limit=2",
            f"{PREFIX}/agents/{fx.ONLINE}?changes=3",
            f"{PREFIX}/incidents?condition=all&limit=10",
            f"{PREFIX}/incidents/{fx.INCIDENT_DISK}",
            f"{PREFIX}/domains?limit=100",
            f"{PREFIX}/domains/{DOMAIN}",
        ]
        for target in targets:
            with self.subTest(target=target):
                status, body = self.via_gateway(target)
                self.assertEqual(status, 200, body)
                self.assertEqual((status, body), self.direct(target))

    def test_domain_fixture_as_the_backend_derived_it(self):
        expect = json.loads(FIXTURE.read_text())["expect"]
        _, body = self.via_gateway(f"{PREFIX}/domains")
        rows = {d["domain"]: d for d in body["domains"]}
        self.assertEqual(sorted(rows), sorted(expect))
        for name, wanted in expect.items():
            with self.subTest(domain=name):
                self.assertEqual(rows[name]["primary"]["status"], wanted["primary"])
                self.assertEqual([i["check"] for i in rows[name]["open_incidents"]],
                                 wanted["open_incidents"])
        _, detail = self.via_gateway(f"{PREFIX}/domains/{DOMAIN}")
        self.assertEqual([i["check"] for i in detail["domain"]["incidents"]["recent"]],
                         expect[DOMAIN]["recent_incidents"])

    def test_cursor_round_trips(self):
        """Pages of one, following next_cursor, add up to the whole list."""
        for path, fixed, key in ((f"{PREFIX}/agents", "", "agents"),
                                 (f"{PREFIX}/incidents", "condition=all&", "incidents"),
                                 (f"{PREFIX}/domains", "", "domains")):
            with self.subTest(path=path):
                seen, cursor = [], None
                for _ in range(20):
                    target = f"{path}?{fixed}limit=1" + (f"&cursor={cursor}" if cursor else "")
                    status, page = self.via_gateway(target)
                    self.assertEqual((status, page), self.direct(target))
                    seen += page[key]
                    cursor = page["next_cursor"]
                    if cursor is None:
                        break
                whole = self.direct(f"{path}?{fixed}limit=500")[1][key]
                self.assertGreater(len(whole), 1)
                self.assertEqual(seen, whole)

    def test_upstream_errors_pass_through(self):
        foreign = encode_cursor(["web-01", fx.ONLINE])   # an Agent cursor on the domain list
        cases = [
            (f"{PREFIX}/agents?limit=0", 400, "invalid_request"),
            (f"{PREFIX}/domains?cursor={foreign}", 400, "invalid_request"),
            (f"{PREFIX}/agents/44444444-4444-4444-8444-444444444444", 404, "not_found"),
            (f"{PREFIX}/incidents/{'e' * 32}", 404, "not_found"),
            (f"{PREFIX}/domains/unknown-domain.com", 404, "not_found"),
        ]
        for target, status, code in cases:
            with self.subTest(target=target):
                got = self.via_gateway(target)
                self.assertEqual(got, self.direct(target))
                self.assertEqual((got[0], got[1]["error"]["code"]), (status, code))

    @unittest.skipIf(os.geteuid() == 0, "root reads every file")
    def test_domain_503_is_isolated(self):
        domain_dir = self.state / "domain"
        mode = domain_dir.stat().st_mode & 0o777
        domain_dir.chmod(0o000)
        try:
            for target in (f"{PREFIX}/domains", f"{PREFIX}/domains/{DOMAIN}"):
                status, body = self.via_gateway(target)
                self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))
            for target in (f"{PREFIX}/agents", f"{PREFIX}/incidents", f"{PREFIX}/agents/{fx.ONLINE}"):
                self.assertEqual(self.via_gateway(target)[0], 200, target)
        finally:
            domain_dir.chmod(mode)
        self.assertEqual(self.via_gateway(f"{PREFIX}/domains")[0], 200)


class Refusals(unittest.TestCase):
    """Refused requests never reach the socket."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.upstream = FakeUpstream(Path(temp.name) / "count.sock",
                                     reply=http_reply(200, {"api_version": "1"}))
        self.addCleanup(self.upstream.close)
        self.gateway = panel_gateway.PanelGateway(self.upstream.path, timeout=2)

    def refused(self, target, status, code, method="GET", headers=None):
        got_status, response_headers, data = self.gateway.handle(method, target, headers)
        body = json.loads(data)
        self.assertEqual((got_status, body["error"]["code"]), (status, code), target)
        self.assertEqual(body["api_version"], "1")
        self.assertIn(("Cache-Control", "no-store"), response_headers)
        return response_headers

    def tearDown(self):
        time.sleep(0.05)
        self.assertEqual(self.upstream.connections, 0)

    def test_writes_and_other_methods(self):
        for method in ("POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "CONNECT", "TRACE"):
            with self.subTest(method=method):
                headers = self.refused(f"{PREFIX}/incidents/{fx.INCIDENT_DISK}", 405,
                                       "method_not_allowed", method=method)
                self.assertIn(("Allow", "GET"), headers)
        for action in ("acknowledge", "close", "silence"):
            with self.subTest(action=action):
                headers = self.refused(f"{PREFIX}/incidents/{fx.INCIDENT_DISK}/{action}", 405,
                                       "method_not_allowed", method="POST",
                                       headers=[("Content-Type", "application/json"),
                                                ("Content-Length", "2")])
                self.assertIn(("Allow", "GET"), headers)

    def test_action_paths_and_unlisted_routes(self):
        for target in (f"{PREFIX}/incidents/{fx.INCIDENT_DISK}/acknowledge",
                       f"{PREFIX}/incidents/{fx.INCIDENT_DISK}/close",
                       f"{PREFIX}/incidents/{fx.INCIDENT_DISK}/silence",
                       f"{PREFIX}/domains/{DOMAIN}/checks",
                       f"{PREFIX}/agents/",
                       f"{PREFIX}/",
                       f"{PREFIX}",
                       "/api/v1/domain-results",
                       "/api/v1/health",
                       "/index.html",
                       f"{PREFIX}/silences"):
            with self.subTest(target=target):
                self.refused(target, 404, "not_found")

    def test_bodies(self):
        cases = [
            [("Content-Length", "5")],
            [("Content-Length", "0"), ("Content-Length", "0")],
            [("Transfer-Encoding", "chunked")],
            [("Transfer-Encoding", "")],
            [("Content-Length", "-1")],
        ]
        for headers in cases:
            with self.subTest(headers=headers):
                self.refused(f"{PREFIX}/agents", 400, "invalid_request", headers=headers)

    def test_ids_and_queries(self):
        cases = [
            (f"{PREFIX}/agents/not-a-uuid", 400),
            (f"{PREFIX}/agents/AAAAAAAA-1111-4111-8111-111111111111", 400),   # not canonical
            (f"{PREFIX}/incidents/{'A' * 32}", 400),
            (f"{PREFIX}/incidents/{'a' * 31}", 400),
            (f"{PREFIX}/domains/VivekShyamm.com", 400),
            (f"{PREFIX}/domains/vivekshyamm.org", 400),
            (f"{PREFIX}/domains/..%2Fetc", 400),
            (f"{PREFIX}/domains/vivekshyamm%2Ecom", 400),
            (f"{PREFIX}/agents?limit=1&limit=2", 400),
            (f"{PREFIX}/agents?changes=1", 400),
            (f"{PREFIX}/agents?limit", 400),
            (f"{PREFIX}/agents?limit=%C2%B2", 400),
            (f"{PREFIX}/agents?limit=-1", 400),
            (f"{PREFIX}/agents?cursor=a%2Bb", 400),
            (f"{PREFIX}/agents?cursor=", 400),
            (f"{PREFIX}/agents?cursor=%FF", 400),
            (f"{PREFIX}/incidents?condition=closed", 400),
            (f"{PREFIX}/incidents/{fx.INCIDENT_DISK}?changes=1", 400),
            (f"{PREFIX}/domains/{DOMAIN}?limit=1", 400),
            (f"{PREFIX}/domains?domain={DOMAIN}", 400),
            (f"{PREFIX}/agents?limit=1#frag", 400),
            (f"http://evil.example{PREFIX}/agents", 400),
            (f"//evil.example{PREFIX}/agents", 400),
            (f"{PREFIX}/agents?limit=1 2", 400),
            (f"{PREFIX}/agents?limit=١", 400),
            (f"{PREFIX}/agents?" + "a" * 2100, 414),
        ]
        for target, status in cases:
            with self.subTest(target=target):
                self.refused(target, status, "invalid_request" if status != 404 else "not_found")


class Upstream(unittest.TestCase):
    """Socket failures, timeouts and invalid answers get gateway codes."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def fake(self, reply):
        self.fakes = getattr(self, "fakes", 0) + 1
        upstream = FakeUpstream(self.root / f"fake-{self.fakes}.sock", reply)
        self.addCleanup(upstream.close)
        return panel_gateway.PanelGateway(upstream.path, timeout=1), upstream

    def answer(self, gateway, target=f"{PREFIX}/agents"):
        status, _, data = gateway.handle("GET", target)
        return status, json.loads(data)

    def test_socket_missing_or_refused(self):
        status, body = self.answer(panel_gateway.PanelGateway(self.root / "absent.sock"))
        self.assertEqual((status, body["error"]["code"]), (503, "upstream_unavailable"))
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(self.root / "stale.sock"))
        stale.close()                                    # bound, nobody listening
        status, body = self.answer(panel_gateway.PanelGateway(self.root / "stale.sock"))
        self.assertEqual((status, body["error"]["code"]), (503, "upstream_unavailable"))

    @unittest.skipIf(os.geteuid() == 0, "root connects to any socket")
    def test_socket_without_permission(self):
        gateway, _ = self.fake(http_reply(200, {"api_version": "1"}))
        os.chmod(gateway.socket_path, 0o000)
        status, body = self.answer(gateway)
        self.assertEqual((status, body["error"]["code"]), (503, "upstream_unavailable"))

    def test_silent_upstream_times_out_within_the_bound(self):
        gateway, upstream = self.fake(None)
        started = time.monotonic()
        status, body = self.answer(gateway)
        self.assertEqual((status, body["error"]["code"]), (504, "upstream_timeout"))
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(upstream.connections, 1)

    def test_trickling_upstream_cannot_extend_the_deadline(self):
        path = str(self.root / "trickle.sock")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(path)
        listener.listen(1)
        self.addCleanup(listener.close)

        def trickle():
            conn, _ = listener.accept()
            conn.recv(65536)
            head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n"
            try:
                conn.sendall(head)
                for _ in range(40):
                    conn.sendall(b" ")
                    time.sleep(0.1)
            except OSError:
                pass
            conn.close()

        threading.Thread(target=trickle, daemon=True).start()
        started = time.monotonic()
        status, body = self.answer(panel_gateway.PanelGateway(path, timeout=1))
        self.assertEqual((status, body["error"]["code"]), (504, "upstream_timeout"))
        self.assertLess(time.monotonic() - started, 2.5)

    def test_invalid_answers(self):
        good_error = {"api_version": "1", "error": {"code": "not_found", "message": "x"}}
        cases = {
            "not json": http_reply(200, b"<html>oops</html>"),
            "wrong content type": http_reply(200, {"api_version": "1"}, "text/html"),
            "wrong api version": http_reply(200, {"api_version": "2", "agents": []}),
            "json array": http_reply(200, b"[]"),
            "error without code": http_reply(404, {"api_version": "1", "error": "nope"}),
            "200 carrying an error": http_reply(200, good_error),
            "bad status line": b"NOT HTTP\r\n\r\n",
            "closed without answer": b"",
            "too large": http_reply(200, b'{"api_version":"1","x":"'
                                    + b"a" * (panel_gateway.MAX_RESPONSE_BYTES + 10) + b'"}'),
            "too large by header": (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                                    b"Content-Length: 999999999\r\n\r\n{}"),
            "short body": (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                           b"Content-Length: 100\r\n\r\n{\"api_version\":\"1\"}"),
            "status out of range": http_reply(99, {"api_version": "1"}),
        }
        for name, reply in cases.items():
            with self.subTest(case=name):
                gateway, upstream = self.fake(reply)
                status, body = self.answer(gateway)
                self.assertEqual((status, body.get("error", {}).get("code")),
                                 (502, "upstream_invalid"), name)

    def test_structured_upstream_status_is_kept(self):
        body = {"api_version": "1", "error": {"code": "state_unavailable", "message": "m"}}
        gateway, _ = self.fake(http_reply(503, body, "application/json; charset=utf-8"))
        self.assertEqual(self.answer(gateway), (503, body))

    def test_upstream_request_is_rebuilt(self):
        """The target sent upstream is the gateway's own, cursor unchanged."""
        received = []
        path = str(self.root / "record.sock")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(path)
        listener.listen(1)
        self.addCleanup(listener.close)

        def record():
            conn, _ = listener.accept()
            received.append(conn.recv(65536))
            conn.sendall(http_reply(200, {"api_version": "1", "agents": [], "next_cursor": None}))
            conn.close()

        thread = threading.Thread(target=record, daemon=True)
        thread.start()
        cursor = encode_cursor(["web-01", fx.ONLINE])
        status, _ = self.answer(panel_gateway.PanelGateway(path),
                                f"{PREFIX}/agents?cursor={cursor}&limit=%32")
        thread.join(timeout=5)
        self.assertEqual(status, 200)
        request_line = received[0].split(b"\r\n")[0].decode()
        self.assertEqual(request_line, f"GET {PREFIX}/agents?limit=2&cursor={cursor} HTTP/1.1")
        self.assertNotIn(b"Cookie", received[0])


class Alerting(GatewayTestCase):
    """GET /api/v1/operator/alerting/status through the gateway (B2)."""

    TARGET = f"{PREFIX}/alerting/status"

    def write(self, data):
        alerts = Path(self.state) / "alerts"
        alerts.mkdir(exist_ok=True)
        path = alerts / "channel-status.json"
        path.write_text(json.dumps(data))
        self.addCleanup(path.unlink, missing_ok=True)

    def test_parity_and_rebuild(self):
        import test_alert_status_view as sample
        data = sample.source(generated_at=fx.NOW - 10, token="123456:secret-token")
        data["routes"][0]["key"] = "0123456789abcdef"
        self.write(data)
        status, body = self.via_gateway(self.TARGET)
        self.assertEqual((status, body), self.direct(self.TARGET))
        self.assertEqual(body["alerting"]["evidence"], "fresh")
        self.assertNotIn("secret-token", json.dumps(body))
        self.assertNotIn("0123456789abcdef", json.dumps(body))
        self.assertEqual(self.gateway.alerting_status(), body["alerting"])

    def test_missing_file_is_an_answer_not_a_failure(self):
        status, body = self.via_gateway(self.TARGET)
        self.assertEqual((status, body["alerting"]["evidence"]), (200, "missing"))
        self.assertEqual(self.gateway.alerting_status()["evidence"], "missing")

    def test_refusals_before_the_socket(self):
        for target, expected in ((self.TARGET + "?verbose=1", 400), (self.TARGET + "/", 404),
                                 (f"{PREFIX}/alerting", 404), (self.TARGET + "/x", 404)):
            with self.subTest(target=target):
                self.assertEqual(self.via_gateway(target)[0], expected)
        self.assertEqual(self.via_gateway(self.TARGET, method="POST")[0], 405)


class AlertingUpstream(unittest.TestCase):
    """PanelGateway.alerting_status() classifies by cause, not by status."""

    setUp, fake, answer = Upstream.setUp, Upstream.fake, Upstream.answer

    def projection(self, **changes):
        import test_alert_status_view as sample
        import alert_status_view
        alerting = alert_status_view.project(("ok", sample.source()), sample.T)
        alerting.update(changes)
        return {"api_version": "1", "alerting": alerting}

    def status_of(self, reply):
        gateway, _ = self.fake(reply)
        return gateway.alerting_status()["evidence"]

    def test_valid_answer_is_checked_and_rebuilt(self):
        body = self.projection()
        body["alerting"]["global"]["chat_id"] = "-1004445556667"
        gateway, _ = self.fake(http_reply(200, body))
        alerting = gateway.alerting_status()
        self.assertEqual(alerting["evidence"], "fresh")
        self.assertNotIn("chat_id", alerting["global"])
        status, data = self.answer(gateway, f"{PREFIX}/alerting/status")
        self.assertEqual(status, 200)
        self.assertNotIn("4445556667", json.dumps(data))

    def test_invalid_payloads(self):
        cases = {
            "contradiction": http_reply(200, self.projection(evidence="stale")),
            "source enum": http_reply(200, self.projection(
                **{"global": dict(self.projection()["alerting"]["global"], delivery="ok")})),
            "not json": http_reply(200, b"{nope"),
            "wrong version": http_reply(200, {"api_version": "2", "alerting": {}}),
            "bad http": b"NONSENSE\r\n\r\n",
        }
        for name, reply in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self.status_of(reply), "invalid")
                gateway, _ = self.fake(reply)
                status, body = self.answer(gateway, f"{PREFIX}/alerting/status")
                self.assertEqual((status, body["error"]["code"]), (502, "upstream_invalid"))

    def test_unavailable_causes(self):
        missing = panel_gateway.PanelGateway(self.root / "absent.sock")
        self.assertEqual(missing.alerting_status()["evidence"], "unavailable")
        error = {"api_version": "1", "error": {"code": "internal", "message": "x"}}
        self.assertEqual(self.status_of(http_reply(500, error)), "unavailable")
        self.assertEqual(self.status_of(http_reply(404, error)), "unavailable")
        self.assertEqual(self.status_of(b""), "unavailable")   # closed without an answer
        gateway, _ = self.fake(None)                            # silent
        started = time.monotonic()
        self.assertEqual(gateway.alerting_status(timeout=0.5)["evidence"], "unavailable")
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(panel_gateway.RUNTIME_TIMEOUT, 3.0)
        claims = gateway.alerting_status(timeout=0.2)
        self.assertEqual((claims["global"], claims["preferences"]), (None, None))


class AlertingReview(unittest.TestCase):
    """B2 review round 1 through a stand-in operator: a chat ID as a channel
    name and an oversized number are invalid payloads, never forwarded."""

    setUp, fake, answer = Upstream.setUp, Upstream.fake, Upstream.answer

    def forged(self, **changes):
        import test_alert_status_view as sample
        import alert_status_view
        alerting = alert_status_view.project(("ok", sample.source()), sample.T)
        alerting.update(changes)
        return {"api_version": "1", "alerting": alerting}

    def test_chat_id_channel_and_oversized_numbers(self):
        for body in (self.forged(channels=["4445556667"]), self.forged(channels=["-1004445556667"]),
                     self.forged(generated_at=10 ** 400), self.forged(age_seconds=10 ** 400)):
            with self.subTest(body=json.dumps(body)[:60]):
                gateway, _ = self.fake(http_reply(200, body))
                self.assertEqual(gateway.alerting_status()["evidence"], "invalid")
                status, data = self.answer(gateway, f"{PREFIX}/alerting/status")
                self.assertEqual((status, data["error"]["code"]), (502, "upstream_invalid"))
                self.assertNotIn("4445556667", json.dumps(data))


class Harness(GatewayTestCase):
    """The browser harness serves the panel and the gateway on one origin."""

    def test_static_and_api_on_one_origin(self):
        server = harness_server(("127.0.0.1", 0), self.socket_path)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        def get(target, method="GET"):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                connection.request(method, target)
                response = connection.getresponse()
                return response.status, response.getheader("Cache-Control"), response.read()
            finally:
                connection.close()

        status, _, page = get("/")
        self.assertEqual(status, 200)
        self.assertIn(b"panel.js", page)
        self.assertEqual(get("/operator-client.js")[0], 200)
        status, cache, data = get(f"{PREFIX}/domains")
        self.assertEqual((status, cache), (200, "no-store"))
        self.assertEqual(len(json.loads(data)["domains"]), 3)
        self.assertEqual(get(f"{PREFIX}/incidents/{fx.INCIDENT_DISK}/close", "POST")[0], 405)
        self.assertEqual(get("/../../etc/passwd")[0], 404)


# ----------------------------------------------------------------------
# Local browser harness
# ----------------------------------------------------------------------

def harness_server(address, socket_path):
    """Static panel files plus the gateway under /api/. Development only:
    no authentication, so it refuses anything but a loopback address."""
    if address[0] not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("the harness listens on loopback only")
    gateway = panel_gateway.PanelGateway(socket_path)

    class Handler(SimpleHTTPRequestHandler):

        timeout = 10        # bounds every receive, including the preview body

        def log_message(self, *args):
            pass

        def _api(self):
            headers = [(name, value) for name, value in self.headers.items()]
            if self.command != "GET":
                # A refused body is never read, so the connection cannot be reused.
                self.close_connection = True
            status, response_headers, data = gateway.handle(
                self.command, self.path, headers, read_body=self.rfile.read)
            self.send_response(status)
            for name, value in response_headers:
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _route(self, static):
            if self.path.startswith("/api/"):
                self._api()
            elif static:
                super().do_GET() if self.command == "GET" else super().do_HEAD()
            else:
                self.send_error(405)

        def do_GET(self):
            self._route(True)

        def do_HEAD(self):
            self._route(True)

        def do_POST(self):
            self._route(False)

        do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_POST

    server = ThreadingHTTPServer(address, partial(Handler, directory=str(STATIC)))
    # The harness's own origin, as a browser on it sends Origin.
    port = server.server_address[1]
    gateway.origins = frozenset({f"http://127.0.0.1:{port}", f"http://localhost:{port}"})
    return server


def serve(port):
    with tempfile.TemporaryDirectory() as temp:
        state = build_state(Path(temp) / "master")
        socket_path = Path(temp) / "operator.sock"
        with operator_server(socket_path, state):
            server = harness_server(("127.0.0.1", port), socket_path)
            print(f"Panel harness: http://127.0.0.1:{server.server_address[1]}/ "
                  f"(fixture data, clock {fx.iso(fx.NOW)}; Ctrl-C to stop)", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                server.server_close()


if __name__ == "__main__":
    options = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    options.add_argument("--serve", action="store_true", help="run the local browser harness")
    options.add_argument("--port", type=int, default=8765)
    args, rest = options.parse_known_args()
    if args.serve:
        serve(args.port)
    else:
        unittest.main(argv=[sys.argv[0], *rest])
