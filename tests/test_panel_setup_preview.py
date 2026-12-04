"""Domain setup preview through the panel gateway (master/panel_gateway.py).

POST /api/v1/operator/domains/setup/preview is the gateway's only POST. A
real operator server with the real dispatcher answers accepted drafts;
counting listeners prove that refused requests never open the socket and
that a refused body is never read.

    python3 -m unittest tests.test_panel_setup_preview -v
"""

import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))
sys.path.insert(0, str(ROOT / "tests"))

import domain_setup  # noqa: E402
import panel_gateway  # noqa: E402
from test_panel_gateway import (  # noqa: E402
    PREFIX, FakeUpstream, GatewayTestCase, harness_server, http_reply)

PREVIEW = f"{PREFIX}/domains/setup/preview"
ORIGIN = "https://master.example:8443"
STEPS = {"domain", "schedules", "notifications", "review"}


class Reader:
    """A request body reader that records how much was asked for."""

    def __init__(self, data):
        self.data, self.asked = data, []

    def __call__(self, size):
        self.asked.append(size)
        chunk, self.data = self.data[:size], self.data[size:]
        return chunk


def preview_headers(body, origin=ORIGIN, content_type="application/json", extra=()):
    headers = [("Host", "master.example:8443"), ("Content-Length", str(len(body))),
               ("Cookie", "session=secret-cookie")]
    if origin is not None:
        headers.append(("Origin", origin))
    if content_type is not None:
        headers.append(("Content-Type", content_type))
    return headers + list(extra)


def draft_bytes(draft):
    return draft if isinstance(draft, bytes) else json.dumps(draft).encode()


class RealPreview(GatewayTestCase):
    """Accepted drafts reach the real operator API and its real dispatcher."""

    def setUp(self):
        super().setUp()
        self.gateway = panel_gateway.PanelGateway(self.socket_path, timeout=10, origins={ORIGIN})
        self.ran = self.root / f"ran-{self._testMethodName[:40]}"
        bin_dir = self.root / f"bin-{self._testMethodName[:40]}"
        bin_dir.mkdir()
        for name in ("crontab", "curl", "systemctl", "logger"):
            stub = bin_dir / name
            stub.write_text(f'#!/bin/sh\necho {name} >> "{self.ran}"\n')
            stub.chmod(0o755)
        path = patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"})
        path.start()
        self.addCleanup(path.stop)

    def post(self, draft, **kwargs):
        body = draft_bytes(draft)
        status, headers, data = self.gateway.handle("POST", PREVIEW, preview_headers(body, **kwargs),
                                                    read_body=Reader(body))
        self.assertIn(("Cache-Control", "no-store"), headers)
        return status, json.loads(data)

    def snapshot(self):
        files = {}
        for path in sorted(self.state.rglob("*")):
            info = path.lstat()
            files[str(path.relative_to(self.state))] = (
                info.st_mode, info.st_size, info.st_mtime_ns,
                path.read_bytes() if path.is_file() else None)
        return files

    def test_valid_draft_with_a_disabled_check(self):
        before = self.snapshot()
        draft = {"domain": "Example.COM", "include_www": False, "timezone": "Europe/London",
                 "checks": {"registration": {"enabled": False},
                            "tls": {"enabled": True, "schedule": "0  9 * * *"}},
                 "notifications": {"channel": "telegram", "destination": "-1001234567890"}}
        status, body = self.post(draft)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["valid"], body["errors"])
        self.assertEqual(body["errors"], {step: [] for step in STEPS})
        self.assertEqual(body["target"]["hostnames"], ["example.com"])
        self.assertEqual(body["config"]["domains"][0]["checks"]["tls"]["schedule"], "0 9 * * *")
        self.assertEqual(body["next_runs"]["registration"], [])
        self.assertEqual(len(body["next_runs"]["dns"]), 3)
        self.assertEqual(body["notifications"]["destination"], "-1001234567890")
        # Saves nothing, schedules nothing, sends nothing.
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.ran.exists(), "a save or notification command ran")

    def test_answer_equals_the_module(self):
        draft = {"domain": "example.com", "checks": {"tls": {"schedule": "0 0 30 2 *"}}}
        status, body = self.post(draft)
        self.assertEqual(status, 200)
        self.assertEqual(body, {"api_version": "1", **domain_setup.preview(draft)})

    def test_errors_are_keyed_by_step(self):
        draft = {"domain": "https://example.com/",
                 "checks": {"https": {"enabled": False}},
                 "notifications": {"channel": "telegram", "destination": "<b>x</b>",
                                   "token": "123456:SECRET-VALUE"},
                 "extra": True}
        status, body = self.post(draft)
        self.assertEqual(status, 200)
        self.assertFalse(body["valid"])
        for step in STEPS:
            self.assertTrue(body["errors"][step], (step, body["errors"]))
        self.assertIsNone(body["config"])
        self.assertNotIn("SECRET-VALUE", json.dumps(body))

    def test_bad_json_is_a_review_error(self):
        for raw in (b"{", b"", b"[]"):
            with self.subTest(raw=raw):
                status, body = self.post(raw)
                self.assertEqual(status, 200)
                self.assertTrue(body["errors"]["review"])

    def test_charset_is_accepted(self):
        status, _ = self.post({"domain": "example.com"},
                              content_type="application/json; charset=utf-8")
        self.assertEqual(status, 200)


class Refusals(unittest.TestCase):
    """Refused preview requests open no socket and read no body."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.upstream = FakeUpstream(Path(temp.name) / "count.sock",
                                     reply=http_reply(200, {"api_version": "1"}))
        self.addCleanup(self.upstream.close)
        self.gateway = panel_gateway.PanelGateway(self.upstream.path, timeout=2, origins={ORIGIN})

    def tearDown(self):
        time.sleep(0.05)
        self.assertEqual(self.upstream.connections, 0)

    def refused(self, status, code, method="POST", target=PREVIEW, headers=None,
                body=b'{"domain":"example.com"}', gateway=None):
        reader = Reader(body)
        headers = preview_headers(body) if headers is None else headers
        got, response_headers, data = (gateway or self.gateway).handle(
            method, target, headers, read_body=reader)
        answer = json.loads(data)
        self.assertEqual((got, answer["error"]["code"]), (status, code), (method, target, headers))
        self.assertEqual(reader.asked, [], "a refused body was read")
        return dict(response_headers)

    def test_cross_site_requests(self):
        body = b"{}"
        cases = {
            "no Origin": preview_headers(body, origin=None),
            "other origin": preview_headers(body, origin="https://evil.example"),
            "other port": preview_headers(body, origin="https://master.example:9443"),
            "scheme downgrade": preview_headers(body, origin="http://master.example:8443"),
            "null origin": preview_headers(body, origin="null"),
            "trailing slash": preview_headers(body, origin=ORIGIN + "/"),
            "two origins": preview_headers(body, extra=[("Origin", ORIGIN)]),
            "cross-site fetch": preview_headers(body, extra=[("Sec-Fetch-Site", "cross-site")]),
            "same-site fetch": preview_headers(body, extra=[("Sec-Fetch-Site", "same-site")]),
            "no fetch site value": preview_headers(body, extra=[("Sec-Fetch-Site", "")]),
        }
        for name, headers in cases.items():
            with self.subTest(name):
                self.refused(403, "forbidden", headers=headers, body=body)

    def test_no_configured_origin_refuses_every_preview(self):
        gateway = panel_gateway.PanelGateway(self.upstream.path, timeout=2)
        self.refused(403, "forbidden", gateway=gateway)

    def test_body_framing(self):
        body = b'{"domain":"example.com"}'
        good = preview_headers(body)

        def without(name):
            return [(k, v) for k, v in good if k != name]

        big = b"x" * (panel_gateway.MAX_PREVIEW_BYTES + 1)
        cases = [
            (400, "invalid_request", without("Content-Length")),
            (400, "invalid_request", good + [("Content-Length", str(len(body)))]),
            (400, "invalid_request", without("Content-Length") + [("Content-Length", "-1")]),
            (400, "invalid_request", without("Content-Length") + [("Content-Length", "1e3")]),
            (400, "invalid_request", without("Content-Length") + [("Content-Length", "١٢")]),
            (400, "invalid_request", good + [("Transfer-Encoding", "chunked")]),
            (413, "invalid_request", preview_headers(big)),
            (415, "unsupported_media_type", without("Content-Type")),
            (415, "unsupported_media_type", preview_headers(body, content_type="text/plain")),
            (415, "unsupported_media_type",
             preview_headers(body, content_type="application/x-www-form-urlencoded")),
            (415, "unsupported_media_type",
             preview_headers(body, content_type="application/json; charset=latin-1")),
            (415, "unsupported_media_type",
             good + [("Content-Type", "application/json")]),
        ]
        for status, code, headers in cases:
            with self.subTest(headers=headers):
                self.refused(status, code, headers=headers)

    def test_targets_and_methods(self):
        for method in ("GET", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
            with self.subTest(method=method):
                headers = self.refused(405, "method_not_allowed", method=method)
                self.assertEqual(headers["Allow"], "POST")
        self.refused(400, "invalid_request", target=PREVIEW + "?dry=1")
        self.refused(400, "invalid_request", target=PREVIEW + "#x")
        # Only the exact preview path takes a POST; every other one stays read-only.
        for target in (PREVIEW + "/", f"{PREFIX}/domains/setup", f"{PREFIX}/domains",
                       f"{PREFIX}/domains/setup/save", f"{PREFIX}/incidents/{'e' * 32}/close",
                       "/api/v1/operator/domains/setup/Preview"):
            with self.subTest(target=target):
                headers = self.refused(405, "method_not_allowed", target=target)
                self.assertEqual(headers["Allow"], "GET")

    def test_body_shorter_than_its_length(self):
        body = b'{"domain":"example.com"}'
        headers = [(k, v) for k, v in preview_headers(body) if k != "Content-Length"]
        reader = Reader(body)
        status, _, data = self.gateway.handle(
            "POST", PREVIEW, headers + [("Content-Length", str(len(body) + 10))], read_body=reader)
        self.assertEqual((status, json.loads(data)["error"]["code"]), (400, "invalid_request"))
        self.assertTrue(all(size <= len(body) + 10 for size in reader.asked))


class Upstream(unittest.TestCase):
    """The preview request is rebuilt by the gateway; odd answers are 502."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def record(self, reply):
        received = []
        path = str(self.root / f"record-{len(os.listdir(self.root))}.sock")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(path)
        listener.listen(1)
        self.addCleanup(listener.close)

        def serve():
            conn, _ = listener.accept()
            conn.settimeout(2)
            data = b""
            try:
                while b"\r\n\r\n" not in data or not data.endswith(b"}"):
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
            except OSError:
                pass
            received.append(data)
            conn.sendall(reply)
            conn.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        return panel_gateway.PanelGateway(path, timeout=1, origins={ORIGIN},
                                          preview_timeout=1), received

    def post(self, gateway, body=b'{"domain":"example.com","include_www":true}'):
        status, _, data = gateway.handle("POST", PREVIEW, preview_headers(body),
                                         read_body=Reader(body))
        return status, json.loads(data)

    def test_request_is_rebuilt_without_browser_headers(self):
        answer = {"api_version": "1", "valid": True,
                  "errors": {step: [] for step in STEPS}, "config": None, "target": None,
                  "notifications": None, "next_runs": {}}
        gateway, received = self.record(http_reply(200, answer))
        body = b'{"domain":"example.com","include_www":true}'
        self.assertEqual(self.post(gateway, body), (200, answer))
        head, _, sent = received[0].partition(b"\r\n\r\n")
        lines = head.decode().split("\r\n")
        self.assertEqual(lines[0], f"POST {PREVIEW} HTTP/1.1")
        self.assertIn("Content-Type: application/json", lines)
        self.assertIn(f"Content-Length: {len(body)}", lines)
        self.assertEqual(sent, body)
        for leaked in (b"Cookie", b"secret-cookie", b"Origin", b"master.example"):
            self.assertNotIn(leaked, received[0])

    def test_invalid_preview_answers(self):
        good = {"api_version": "1", "valid": True, "errors": {step: [] for step in STEPS},
                "config": None, "target": None, "notifications": None, "next_runs": {}}
        cases = {
            "no valid": {k: v for k, v in good.items() if k != "valid"},
            "valid not bool": {**good, "valid": "yes"},
            "missing step": {**good, "errors": {"domain": [], "schedules": [], "review": []}},
            "extra step": {**good, "errors": {**good["errors"], "save": []}},
            "message not text": {**good, "errors": {**good["errors"], "domain": [{"x": 1}]}},
            "next_runs list": {**good, "next_runs": []},
            "config list": {**good, "config": []},
        }
        for name, answer in cases.items():
            with self.subTest(name):
                gateway, _ = self.record(http_reply(200, answer))
                status, body = self.post(gateway)
                self.assertEqual((status, body["error"]["code"]), (502, "upstream_invalid"))

    def test_upstream_refusal_passes_through(self):
        refusal = {"api_version": "1", "error": {"code": "forbidden",
                                                 "message": "The caller's user ID could not be verified."}}
        gateway, _ = self.record(http_reply(403, refusal))
        self.assertEqual(self.post(gateway), (403, refusal))

    def test_silent_preview_times_out_within_its_bound(self):
        upstream = FakeUpstream(self.root / "silent.sock", reply=None)
        self.addCleanup(upstream.close)
        gateway = panel_gateway.PanelGateway(upstream.path, origins={ORIGIN}, preview_timeout=1)
        started = time.monotonic()
        status, body = self.post(gateway)
        self.assertEqual((status, body["error"]["code"]), (504, "upstream_timeout"))
        self.assertLess(time.monotonic() - started, 3)

    def test_socket_missing(self):
        gateway = panel_gateway.PanelGateway(self.root / "absent.sock", origins={ORIGIN})
        status, body = self.post(gateway)
        self.assertEqual((status, body["error"]["code"]), (503, "upstream_unavailable"))

    def test_preview_has_its_own_longer_timeout(self):
        self.assertGreater(panel_gateway.PREVIEW_TIMEOUT, domain_setup.TOTAL_TIMEOUT)
        self.assertEqual(panel_gateway.MAX_PREVIEW_BYTES, domain_setup.MAX_DRAFT_BYTES)


class Harness(GatewayTestCase):
    """The browser harness accepts the preview from its own origin only."""

    def test_preview_over_http(self):
        server = harness_server(("127.0.0.1", 0), self.socket_path)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        body = json.dumps({"domain": "example.com"}).encode()

        def post(origin):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            headers = {"Content-Type": "application/json"}
            if origin:
                headers["Origin"] = origin
            try:
                connection.request("POST", PREVIEW, body=body, headers=headers)
                response = connection.getresponse()
                return response.status, json.loads(response.read())
            finally:
                connection.close()

        status, answer = post(f"http://127.0.0.1:{port}")
        self.assertEqual(status, 200, answer)
        self.assertIn("next_runs", answer)
        self.assertEqual(post("http://evil.example")[0], 403)
        self.assertEqual(post(None)[0], 403)


if __name__ == "__main__":
    unittest.main()
