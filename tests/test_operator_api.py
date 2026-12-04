"""Operator API over a temporary Unix socket (roadmap step 2, read-only).

A real server on a socket in a temporary directory, real HTTP requests:
answers match the projections, errors are stable, the API is read-only,
the socket is not world-accessible, and the caller's user ID is known.
"""

import errno
import http.client
import io
import json
import os
import socket
import stat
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

import operator_api  # noqa: E402
import operator_fixtures as fx  # noqa: E402
import operator_view  # noqa: E402
from operator_view import OperatorView, encode_cursor  # noqa: E402


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=5)
        self.path_ = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(self.path_)


class ApiTestCase(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = fx.build(self.root)
        self.socket_path = str(self.root / "operator.sock")

        # The projections use the real clock in the server; pin it.
        clock = patch.object(operator_view.time, "time", return_value=fx.NOW)
        clock.start()
        self.addCleanup(clock.stop)

        self.server = operator_api.OperatorServer(self.socket_path, self.state)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()

        def stop():
            self.server.shutdown()
            thread.join(timeout=5)
            self.server.server_close()

        self.addCleanup(stop)

    def call(self, method, target, body=None, headers=None):
        connection = UnixConnection(self.socket_path)
        try:
            connection.request(method, target, body=body, headers=headers or {})
            response = connection.getresponse()
            data = response.read()
            return response.status, (json.loads(data) if data else None), response
        finally:
            connection.close()

    def get(self, target):
        status, body, _ = self.call("GET", target)
        return status, body

    def call_at(self, path, target):
        connection = UnixConnection(path)
        try:
            connection.request("GET", target)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()


class ContractTests(ApiTestCase):

    def test_reads_match_the_projections(self):
        view = OperatorView(self.state, now=fx.NOW)
        cases = [
            ("/api/v1/operator/agents", view.agents()),
            ("/api/v1/operator/agents?limit=2", view.agents(limit="2")),
            (f"/api/v1/operator/agents/{fx.ONLINE}?changes=1", view.agent(fx.ONLINE, changes="1")),
            ("/api/v1/operator/incidents?condition=all", view.incidents(condition="all")),
            (f"/api/v1/operator/incidents/{fx.INCIDENT_CRON}", view.incident(fx.INCIDENT_CRON)),
        ]
        for target, expected in cases:
            with self.subTest(target=target):
                self.assertEqual(self.get(target), (200, expected))

    def test_cursor_round_trip_over_http(self):
        status, first = self.get("/api/v1/operator/agents?limit=1")
        status2, second = self.get(f"/api/v1/operator/agents?limit=1&cursor={first['next_cursor']}")

        self.assertEqual((status, status2), (200, 200))
        self.assertNotEqual(first["agents"][0]["agent_id"], second["agents"][0]["agent_id"])

    def test_errors_have_stable_codes(self):
        cases = [
            ("/api/v1/operator/nothing", 404, "not_found"),
            ("/api/v1/other", 404, "not_found"),
            ("/api/v1/operator/agents/44444444-4444-4444-8444-444444444444", 404, "not_found"),
            ("/api/v1/operator/agents/not-a-uuid", 400, "invalid_request"),
            ("/api/v1/operator/agents?limit=9999", 400, "invalid_request"),
            ("/api/v1/operator/agents?sort=name", 400, "invalid_request"),
            ("/api/v1/operator/agents?limit=1&limit=2", 400, "invalid_request"),
            ("/api/v1/operator/incidents?condition", 400, "invalid_request"),
            ("/api/v1/operator/incidents/" + "z" * 32, 400, "invalid_request"),
            ("/api/v1/operator/agents?" + "a" * 3000, 414, "invalid_request"),
        ]
        for target, status, code in cases:
            with self.subTest(target=target[:60]):
                got_status, body = self.get(target)
                self.assertEqual((got_status, body["error"]["code"]), (status, code))
                self.assertTrue(body["error"]["message"])

    def test_bad_limits_and_cursors_get_400_not_a_dropped_connection(self):
        """Regressions: these raised inside the handler, so the client got
        no HTTP answer at all."""
        cases = [
            "/api/v1/operator/agents?limit=%C2%B2",
            "/api/v1/operator/agents?limit=%D9%A1",
            f"/api/v1/operator/agents/{fx.ONLINE}?changes=%C2%B2",
            "/api/v1/operator/incidents?limit=%C2%B2",
            "/api/v1/operator/agents?cursor=" + encode_cursor([1, "x"]),
            "/api/v1/operator/incidents?condition=all&cursor=" + encode_cursor(["a", "b"]),
        ]
        for target in cases:
            with self.subTest(target=target):
                status, body = self.get(target)
                self.assertEqual((status, body["error"]["code"]), (400, "invalid_request"))
        self.assertEqual(self.get("/api/v1/operator/agents")[0], 200)  # still serving

    @unittest.skipIf(os.geteuid() == 0, "root can read a mode 000 directory")
    def test_unreadable_registry_is_503(self):
        registry = self.state / "registry"
        registry.chmod(0)
        self.addCleanup(registry.chmod, 0o755)

        for target in ("/api/v1/operator/agents", f"/api/v1/operator/agents/{fx.ONLINE}"):
            with self.subTest(target=target):
                status, body = self.get(target)
                self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))

    def test_state_unavailable_is_503(self):
        self.server.state_dir = self.root / "gone"
        status, body = self.get("/api/v1/operator/agents")

        self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))

    def test_other_writes_are_refused(self):
        # Only POST to an incident's acknowledge action is a write.
        cases = [(method, f"/api/v1/operator/incidents/{fx.INCIDENT_DISK}/{action}")
                 for method in ("PUT", "PATCH", "DELETE") for action in ("acknowledge", "close")]
        cases += [("POST", target) for target in (
            "/api/v1/operator/agents", f"/api/v1/operator/incidents/{fx.INCIDENT_DISK}",
            f"/api/v1/operator/incidents/{fx.INCIDENT_DISK}/silence", "/api/v1/operator/domains")]
        for method, target in cases:
            with self.subTest(method=method, target=target):
                status, body, response = self.call(method, target, body=b"{}")
                self.assertEqual((status, body["error"]["code"]), (405, "method_not_allowed"))
                self.assertEqual(response.getheader("Allow"), "GET")

        incident = self.state / "alerts" / "incidents" / "open" / f"{fx.INCIDENT_DISK}.json"
        self.assertFalse(json.loads(incident.read_text())["acknowledged"])

    def raw_exchange(self, head, body=b"", pause=0.3):
        """Send the request head, wait, then the body, and read the reply:
        the way a slow client (or an unlucky schedule) sends a request.
        Returns (status line, error raised while sending the body)."""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(5)
        sock.connect(self.socket_path)
        try:
            sock.sendall(head)
            send_error = None
            if body:
                time.sleep(pause)
                try:
                    sock.sendall(body)
                except OSError as failure:
                    send_error = failure
            reply = b""
            try:
                while b"\r\n" not in reply:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    reply += chunk
            except OSError as failure:
                send_error = send_error or failure
            return reply.split(b"\r\n", 1)[0].decode("latin-1"), send_error
        finally:
            sock.close()

    def test_refused_method_reads_the_body_before_answering(self):
        """Regression (lab, AlmaLinux .118): a POST with a body got a broken
        pipe instead of 405, because the server answered and closed before
        the client had sent its body."""
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                status, send_error = self.raw_exchange(
                    f"{method} /api/v1/operator/agents HTTP/1.1\r\nHost: x\r\n"
                    "Content-Type: application/json\r\nContent-Length: 2\r\n\r\n".encode(),
                    b"{}")
                self.assertIsNone(send_error)
                self.assertEqual(status, "HTTP/1.0 405 Method Not Allowed")
        self.assertEqual(self.get("/api/v1/operator/agents")[0], 200)

    def test_get_with_a_body_still_answers(self):
        status, send_error = self.raw_exchange(
            b"GET /api/v1/operator/agents HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\n\r\n", b"{}")
        self.assertIsNone(send_error)
        self.assertEqual(status, "HTTP/1.0 200 OK")

    def raw_reply(self, data, half_close=False, trickle=None, budget=5):
        """Send raw bytes and return everything the server sent back before
        closing, plus the elapsed time. half_close shuts down our sending
        side afterwards (premature EOF). trickle = (count, gap) then sends
        one more byte every `gap` seconds, `count` times, stopping early
        when the server closes."""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(budget)
        sock.connect(self.socket_path)
        started = time.monotonic()
        try:
            sock.sendall(data)
            if half_close:
                sock.shutdown(socket.SHUT_WR)
            if trickle:
                count, gap = trickle
                for _ in range(count):
                    time.sleep(gap)
                    try:
                        sock.sendall(b"x")
                    except OSError:
                        break
            reply = b""
            try:
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    reply += chunk
            except OSError:
                pass
            return reply, time.monotonic() - started
        finally:
            sock.close()

    def head(self, method, *headers):
        lines = [f"{method} /api/v1/operator/agents HTTP/1.1", "Host: x", *headers, "", ""]
        return "\r\n".join(lines).encode()

    def status_and_code(self, reply):
        status = reply.split(b"\r\n", 1)[0].decode("latin-1")
        body = reply.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in reply else b""
        code = json.loads(body)["error"]["code"] if body.strip() else None
        return status, code

    def test_refused_framing_gets_an_error_without_draining(self):
        """Framing the server will not read is answered at once (400 or
        413), the connection closed, and nothing routed, for GET too."""
        cases = [
            (("Content-Length: 2", "Content-Length: 2"), "400", "duplicate Content-Length"),
            (("Content-Length: 2", "Content-Length: 3"), "400", "conflicting Content-Length"),
            (("Content-Length: abc",), "400", "not a number"),
            (("Content-Length: -1",), "400", "negative"),
            (("Content-Length: +2",), "400", "signed"),
            (("Content-Length: ٢",), "400", "non-ASCII digit"),
            (("Content-Length: 65537",), "413", "one over the cap"),
            (("Content-Length: " + "9" * 40,), "413", "40 digits, never converted"),
            (("Transfer-Encoding: chunked",), "400", "chunked"),
            (("Transfer-Encoding:",), "400", "empty Transfer-Encoding"),
            (("Transfer-Encoding: chunked", "Content-Length: 2"), "400", "both headers"),
        ]
        for method in ("GET", "POST"):
            for headers, status, name in cases:
                with self.subTest(method=method, case=name):
                    reply, elapsed = self.raw_reply(self.head(method, *headers))
                    line, code = self.status_and_code(reply)
                    self.assertTrue(line.startswith(f"HTTP/1.0 {status} "), line)
                    self.assertEqual(code, "invalid_request")
                    self.assertNotIn(b'"agents"', reply)      # never routed
                    self.assertLess(elapsed, 2)
        self.assertEqual(self.get("/api/v1/operator/agents")[0], 200)

    def test_no_body_and_a_body_at_the_cap_are_accepted(self):
        reply, _ = self.raw_reply(self.head("GET"))
        self.assertTrue(reply.startswith(b"HTTP/1.0 200 "))
        body = b"x" * operator_api.MAX_DISCARD_BYTES
        reply, _ = self.raw_reply(self.head("POST", f"Content-Length: {len(body)}") + body)
        self.assertEqual(self.status_and_code(reply), ("HTTP/1.0 405 Method Not Allowed", "method_not_allowed"))
        reply, _ = self.raw_reply(self.head("GET", "Content-Length: 00002") + b"{}")
        self.assertTrue(reply.startswith(b"HTTP/1.0 200 "))

    def test_premature_end_of_body_is_not_routed(self):
        """A declared body that ends early (the client closes its side)
        gets no answer: no GET result, no 405."""
        for method in ("GET", "POST"):
            with self.subTest(method=method):
                reply, elapsed = self.raw_reply(self.head(method, "Content-Length: 10") + b"abc",
                                                half_close=True)
                self.assertEqual(reply, b"")
                self.assertLess(elapsed, 2)
        self.assertEqual(self.get("/api/v1/operator/agents")[0], 200)

    def test_slow_body_is_cut_at_the_total_deadline(self):
        """A client that keeps making progress (a byte every 0.1 s, each
        well inside the inactivity timeout) is still cut off when the total
        body budget runs out, gets no answer, and the server then serves
        the next request."""
        with patch.object(operator_api, "BODY_DEADLINE", 0.8):
            for method in ("GET", "POST"):
                with self.subTest(method=method):
                    reply, elapsed = self.raw_reply(
                        self.head(method, "Content-Length: 100"), trickle=(40, 0.1), budget=6)
                    self.assertEqual(reply, b"")
                    self.assertGreaterEqual(elapsed, 0.8)
                    self.assertLess(elapsed, 2.5)          # 40 bytes would take 4 s
        self.assertEqual(self.get("/api/v1/operator/agents")[0], 200)

    def test_body_within_the_deadline_still_answers(self):
        """The delayed body of the lab regression arrives well inside the
        budget, in several pieces: 405 for POST, 200 for GET."""
        with patch.object(operator_api, "BODY_DEADLINE", 3):
            reply, _ = self.raw_reply(self.head("POST", "Content-Length: 3") + b"a", trickle=(2, 0.3))
            self.assertEqual(self.status_and_code(reply), ("HTTP/1.0 405 Method Not Allowed", "method_not_allowed"))
            reply, _ = self.raw_reply(self.head("GET", "Content-Length: 3") + b"a", trickle=(2, 0.3))
            self.assertTrue(reply.startswith(b"HTTP/1.0 200 "))

    def test_responses_are_not_cached(self):
        _, _, response = self.call("GET", "/api/v1/operator/agents")
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertEqual(response.getheader("Content-Type"), "application/json")


class AcknowledgeApiTests(ApiTestCase):
    """POST /incidents/{id}/acknowledge over the socket. The action itself
    is covered in test_operator_actions; this checks the HTTP side."""

    def setUp(self):
        super().setUp()
        (self.state / "alerts" / "run.lock").touch()
        (self.state / "alerts" / "audit").mkdir()
        self.record = self.state / "alerts" / "incidents" / "open" / f"{fx.INCIDENT_DISK}.json"
        self.target = f"/api/v1/operator/incidents/{fx.INCIDENT_DISK}/acknowledge"

    def current(self):
        return self.get(f"/api/v1/operator/incidents/{fx.INCIDENT_DISK}")[1]["incident"]["revision"]

    def post(self, target, body, content_type="application/json"):
        headers = {"Content-Type": content_type} if content_type else {}
        status, answer, _ = self.call("POST", target, body=body, headers=headers)
        return status, answer

    def test_acknowledge_then_repeat(self):
        rev = self.current()
        status, body = self.post(self.target, json.dumps({"revision": rev}).encode())
        self.assertEqual((status, body["changed"], body["audit"]), (200, True, "recorded"))
        self.assertEqual(body["acknowledged_by"]["uid"], os.getuid())
        self.assertEqual(self.server.last_peer_uid, os.getuid())

        incident = self.get(f"/api/v1/operator/incidents/{fx.INCIDENT_DISK}")[1]["incident"]
        self.assertEqual((incident["lifecycle"], incident["revision"]), ("acknowledged", body["revision"]))
        self.assertEqual(incident["acknowledged_by"], body["acknowledged_by"])

        status, again = self.post(self.target, json.dumps({"revision": rev}).encode())
        self.assertEqual((status, again["changed"], again["audit"]), (200, False, "not_written"))

    def test_stale_revision_is_409(self):
        status, body = self.post(self.target, b'{"revision": "0000000000000000"}')
        self.assertEqual((status, body["error"]["code"], body["revision"]),
                         (409, "stale_revision", self.current()))

    def test_refusals_leave_the_record_unchanged(self):
        data = self.record.read_bytes()
        rev = self.current().encode()
        good = b'{"revision": "' + rev + b'"}'
        cases = [
            ("bad id", "/api/v1/operator/incidents/NOT-AN-ID/acknowledge", good, "application/json", 400),
            ("query string", self.target + "?force=1", good, "application/json", 400),
            ("media type", self.target, good, "text/plain", 415),
            ("no media type", self.target, good, None, 415),
            ("extra field", self.target, b'{"revision": "' + rev + b'", "uid": 0}', "application/json", 400),
            ("not JSON", self.target, b"revision=" + rev, "application/json", 400),
            ("over 1 KiB", self.target, b" " * 1025, "application/json", 413),
        ]
        for name, target, body, content_type, expected in cases:
            with self.subTest(name):
                status, answer = self.post(target, body, content_type)
                self.assertEqual(status, expected, answer)
        self.assertEqual(self.record.read_bytes(), data)

    def test_body_framing_rules_apply(self):
        data = self.record.read_bytes()
        head = (f"POST {self.target} HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n").encode()
        for name, extra, expected in (
                ("chunked", b"Transfer-Encoding: chunked\r\n", b" 400 "),
                ("two lengths", b"Content-Length: 2\r\nContent-Length: 2\r\n", b" 400 ")):
            with self.subTest(name):
                reply, _ = ContractTests.raw_reply(self, head + extra + b"\r\n{}")
                self.assertIn(expected, reply.split(b"\r\n", 1)[0])
        # A body that ends early gets no answer and changes nothing.
        reply, _ = ContractTests.raw_reply(self, head + b"Content-Length: 40\r\n\r\n{", half_close=True)
        self.assertEqual(reply, b"")
        self.assertEqual(self.record.read_bytes(), data)

    def test_unverified_peer_is_403(self):
        data = self.record.read_bytes()
        with patch.object(operator_api, "peer_uid", return_value=None):
            status, body = self.post(self.target, json.dumps({"revision": self.current()}).encode())
        self.assertEqual((status, body["error"]["code"]), (403, "forbidden"))
        self.assertEqual(self.record.read_bytes(), data)

    def test_missing_engine_lock_is_503(self):
        (self.state / "alerts" / "run.lock").unlink()
        status, body = self.post(self.target, json.dumps({"revision": self.current()}).encode())
        self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))
        self.assertFalse((self.state / "alerts" / "run.lock").exists())


class CloseApiTests(ApiTestCase):
    """POST /incidents/{id}/close over the socket: routing, the 2 KiB close
    body limit (acknowledge keeps 1 KiB), parsing and the answer."""

    def setUp(self):
        super().setUp()
        (self.state / "alerts" / "run.lock").touch()
        (self.state / "alerts" / "audit").mkdir()
        self.record = self.state / "alerts" / "incidents" / "open" / f"{fx.INCIDENT_DISK}.json"
        self.target = f"/api/v1/operator/incidents/{fx.INCIDENT_DISK}/close"

    def current(self):
        return self.get(f"/api/v1/operator/incidents/{fx.INCIDENT_DISK}")[1]["incident"]["revision"]

    def post(self, target, body, content_type="application/json"):
        headers = {"Content-Type": content_type} if content_type else {}
        status, answer, _ = self.call("POST", target, body=body, headers=headers)
        return status, answer

    def sized(self, size, reason="x", action="close"):
        """A valid body padded with JSON whitespace to exactly `size` bytes."""
        fields = {"revision": self.current()}
        if action == "close":
            fields["reason"] = reason
        body = json.dumps(fields).encode()
        self.assertLessEqual(len(body), size)
        return body + b" " * (size - len(body))

    def test_close_then_read_it_back(self):
        status, body = self.post(self.target, json.dumps({"revision": self.current(), "reason": " replaced "}).encode())
        self.assertEqual((status, body["changed"], body["lifecycle"], body["condition"], body["close_reason"]),
                         (200, True, "closed", "active", "replaced"))
        self.assertEqual(body["closed_by"]["uid"], os.getuid())
        incident = self.get(f"/api/v1/operator/incidents/{fx.INCIDENT_DISK}")[1]["incident"]
        self.assertEqual((incident["lifecycle"], incident["close_reason"], incident["revision"]),
                         ("closed", "replaced", body["revision"]))
        active = self.get("/api/v1/operator/incidents?condition=active")[1]["incidents"]
        self.assertIn(fx.INCIDENT_DISK, [row["incident_id"] for row in active])
        status, again = self.post(f"/api/v1/operator/incidents/{fx.INCIDENT_DISK}/acknowledge",
                                  json.dumps({"revision": body["revision"]}).encode())
        self.assertEqual((status, again["error"]["code"]), (409, "incident_closed"))

    def test_160_escaped_astral_characters_fit_the_close_limit(self):
        body = json.dumps({"revision": self.current(), "reason": "\U0001F600" * 160}).encode()   # \u escapes
        self.assertGreater(len(body), 1024)
        self.assertLessEqual(len(body), 2048)
        status, answer = self.post(self.target, body)
        self.assertEqual((status, answer["close_reason"]), (200, "\U0001F600" * 160))

    def test_close_body_limit_is_2048_bytes(self):
        status, answer = self.post(self.target, self.sized(2048))
        self.assertEqual((status, answer.get("changed")), (200, True))
        data = self.record.read_bytes()
        status, answer, _ = self.call(
            "POST", f"/api/v1/operator/incidents/{fx.INCIDENT_CRON}/close",
            headers={"Content-Length": "2049"},
        )
        self.assertEqual((status, answer["error"]["code"]), (413, "invalid_request"))
        self.assertIn("2048", answer["error"]["message"])
        self.assertEqual(self.record.read_bytes(), data)

    def test_acknowledge_body_limit_stays_1024_bytes(self):
        status, answer, _ = self.call(
            "POST", f"/api/v1/operator/incidents/{fx.INCIDENT_DISK}/acknowledge",
            headers={"Content-Length": "1025"},
        )
        self.assertEqual((status, answer["error"]["code"]), (413, "invalid_request"))
        self.assertIn("1024", answer["error"]["message"])
        status, answer = self.post(f"/api/v1/operator/incidents/{fx.INCIDENT_DISK}/acknowledge",
                                   self.sized(1024, action="acknowledge"))
        self.assertEqual((status, answer.get("changed")), (200, True))

    def test_refusals_leave_the_record_unchanged(self):
        data = self.record.read_bytes()
        rev = self.current()
        cases = [
            ("bad id", "/api/v1/operator/incidents/NOT-AN-ID/close", {"revision": rev, "reason": "x"}, 400),
            ("query", self.target + "?force=1", {"revision": rev, "reason": "x"}, 400),
            ("no reason", self.target, {"revision": rev}, 400),
            ("blank reason", self.target, {"revision": rev, "reason": "   "}, 400),
            ("control character", self.target, {"revision": rev, "reason": "a\nb"}, 400),
            ("161 characters", self.target, {"revision": rev, "reason": "x" * 161}, 400),
            ("extra member", self.target, {"revision": rev, "reason": "x", "uid": 0}, 400),
            ("stale", self.target, {"revision": "0" * 16, "reason": "x"}, 409),
        ]
        for name, target, body, expected in cases:
            with self.subTest(name):
                self.assertEqual(self.post(target, json.dumps(body).encode())[0], expected)
        self.assertEqual(self.post(self.target, json.dumps({"revision": rev, "reason": "x"}).encode(),
                                   "text/plain")[0], 415)
        with patch.object(operator_api, "peer_uid", return_value=None):
            self.assertEqual(self.post(self.target, json.dumps({"revision": rev, "reason": "x"}).encode())[0], 403)
        self.assertEqual(self.record.read_bytes(), data)


class SocketTests(ApiTestCase):

    def test_socket_is_owner_and_group_only(self):
        mode = os.stat(self.socket_path).st_mode

        self.assertTrue(stat.S_ISSOCK(mode))
        self.assertEqual(stat.S_IMODE(mode), 0o660)

    def test_caller_uid_is_known(self):
        self.get("/api/v1/operator/agents")
        self.assertEqual(self.server.last_peer_uid, os.getuid())

    def test_a_second_server_on_a_live_socket_is_refused(self):
        with self.assertRaises(OSError) as caught:
            operator_api.OperatorServer(self.socket_path, self.state)
        self.assertIn("already running", str(caught.exception))
        self.assertEqual(self.get("/api/v1/operator/agents")[0], 200)  # the first still serves

    def test_regular_file_at_the_path_is_never_replaced(self):
        path = self.root / "not-a-socket"
        path.write_text("keep me")

        with self.assertRaises(OSError):
            operator_api.OperatorServer(str(path), self.state)
        self.assertEqual(path.read_text(), "keep me")

    def foreign_listener(self, name):
        """A live socket at a path whose lock nobody holds: a listener that
        does not cooperate (for example an older version)."""
        path = str(self.root / name)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(path)
        listener.listen(1)
        self.addCleanup(listener.close)
        return path

    def test_foreign_live_listener_is_refused(self):
        path = self.foreign_listener("foreign.sock")
        with self.assertRaises(OSError) as caught:
            operator_api.OperatorServer(path, self.state)
        self.assertIn("already listening", str(caught.exception))
        self.assertTrue(stat.S_ISSOCK(os.stat(path).st_mode))

    def test_ambiguous_probe_failure_keeps_the_socket(self):
        """Only ECONNREFUSED proves a socket stale. A refused permission or
        a full backlog may hide a live server: refuse to start, keep it."""
        path = self.foreign_listener("ambiguous.sock")
        before = operator_api.identity(os.lstat(path))
        for failure in (PermissionError(errno.EACCES, "Permission denied"),
                        BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"),
                        TimeoutError("timed out")):
            with self.subTest(failure=type(failure).__name__):
                with patch.object(socket.socket, "connect", side_effect=failure):
                    with self.assertRaises(OSError) as caught:
                        operator_api.OperatorServer(path, self.state)
                self.assertIn("not replacing it", str(caught.exception))
                self.assertEqual(operator_api.identity(os.lstat(path)), before)
                # The refused start released its lock: a later start can lock.
                fd = operator_api.OperatorServer._acquire_lock(type("L", (), {
                    "lock_path": Path(path + ".lock"), "socket_path": path})())
                os.close(fd)

    def test_exiting_server_never_removes_a_socket_it_did_not_create(self):
        # The path now holds someone else's socket (the first server's file
        # was removed by hand and replaced). On exit the first server must
        # leave it alone.
        os.unlink(self.socket_path)
        other = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        other.bind(self.socket_path)
        self.addCleanup(other.close)
        theirs = operator_api.identity(os.lstat(self.socket_path))

        self.server.server_close()

        self.assertEqual(operator_api.identity(os.lstat(self.socket_path)), theirs)

    def test_stale_removal_spares_a_socket_created_meanwhile(self):
        path = str(self.root / "race.sock")
        old = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old.bind(path)
        old.close()
        seen = os.lstat(path)          # what the probe looked at
        os.unlink(path)                # meanwhile: replaced by another socket
        new = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        new.bind(path)
        self.addCleanup(new.close)
        created = operator_api.identity(os.lstat(path))

        holder = type("Holder", (), {"socket_path": Path(path)})()
        operator_api.OperatorServer._unlink_if_same(holder, seen)

        self.assertTrue(os.path.exists(path))
        self.assertEqual(operator_api.identity(os.lstat(path)), created)

        # The same file it looked at is removed.
        operator_api.OperatorServer._unlink_if_same(holder, os.lstat(path))
        self.assertFalse(os.path.exists(path))

    def test_lock_held_elsewhere_blocks_reclaiming_a_stale_socket(self):
        """A stale-looking socket is not reclaimed while another instance
        holds the lock: it may be between bind and listen, which also
        answers ECONNREFUSED."""
        path = str(self.root / "starting.sock")
        half = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        half.bind(path)                      # bound, not yet listening
        self.addCleanup(half.close)
        holder = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, holder)
        import fcntl
        fcntl.flock(holder, fcntl.LOCK_EX)
        before = operator_api.identity(os.lstat(path))

        with self.assertRaises(OSError) as caught:
            operator_api.OperatorServer(path, self.state)

        self.assertIn("already running", str(caught.exception))
        self.assertEqual(operator_api.identity(os.lstat(path)), before)

    def test_symlink_at_the_lock_path_is_refused(self):
        path = str(self.root / "linked.sock")
        target = self.root / "elsewhere"
        target.write_text("keep me")
        os.symlink(target, path + ".lock")

        with self.assertRaises(OSError):
            operator_api.OperatorServer(path, self.state)
        self.assertEqual(target.read_text(), "keep me")
        self.assertFalse(os.path.exists(path))

    def test_concurrent_startup_has_exactly_one_winner(self):
        path = str(self.root / "race.sock")
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(path)
        stale.close()                        # a stale socket to fight over
        contenders = 8
        barrier = threading.Barrier(contenders)
        started, refused, lock = [], [], threading.Lock()

        def contend():
            barrier.wait()
            try:
                server = operator_api.OperatorServer(path, self.state)
            except OSError as failure:
                with lock:
                    refused.append(str(failure))
            else:
                with lock:
                    started.append(server)

        threads = [threading.Thread(target=contend) for _ in range(contenders)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(len(started), 1, refused)
        self.assertEqual(len(refused), contenders - 1)
        winner = started[0]
        self.assertEqual(operator_api.identity(os.lstat(path)), winner.socket_identity)
        serving = threading.Thread(target=winner.serve_forever, daemon=True)
        serving.start()
        try:
            self.assertEqual(self.call_at(path, "/api/v1/operator/agents")[0], 200)
        finally:
            winner.shutdown()
            serving.join(timeout=5)
            winner.server_close()
        self.assertFalse(os.path.exists(path))

    def test_start_during_shutdown_never_loses_the_new_socket(self):
        """A new instance retrying while the old one stops either waits
        for the lock or starts after the old one has removed its socket:
        the socket that remains is always the live server's."""
        for _ in range(20):
            path = str(self.root / "handover.sock")
            old = operator_api.OperatorServer(path, self.state)
            result = {}

            def successor():
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    try:
                        result["server"] = operator_api.OperatorServer(path, self.state)
                        return
                    except OSError:
                        time.sleep(0.001)

            thread = threading.Thread(target=successor)
            thread.start()
            old.server_close()
            thread.join(timeout=10)

            new = result["server"]
            try:
                self.assertEqual(operator_api.identity(os.lstat(path)), new.socket_identity)
            finally:
                new.server_close()
            self.assertFalse(os.path.exists(path))

    def test_stale_socket_is_replaced(self):
        stale = str(self.root / "stale.sock")
        leftover = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        leftover.bind(stale)
        leftover.close()  # file stays, nobody listens

        server = operator_api.OperatorServer(stale, self.state)
        try:
            self.assertTrue(stat.S_ISSOCK(os.stat(stale).st_mode))
        finally:
            server.server_close()
        self.assertFalse(os.path.exists(stale))  # removed on close


class ClientHangupTests(ApiTestCase):
    """The .105 lab finding: the lab's client read the 405 status line and
    exited before the body was written, and the server's BrokenPipeError
    reached the journal as a traceback."""

    def test_client_leaving_after_the_headers_logs_one_line(self):
        # Hold the server between the header write and the body write
        # until the client has closed, so the race happens every time.
        closed = threading.Event()
        original = operator_api.OperatorHandler.flush_headers

        def flush_then_wait(handler):
            original(handler)
            closed.wait(2)

        log = io.StringIO()
        with patch.object(operator_api.OperatorHandler, "flush_headers", flush_then_wait), \
                patch("sys.stderr", log):
            for method in ("POST", "GET"):
                closed.clear()
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(5)
                sock.connect(self.socket_path)
                body = b"{}" if method == "POST" else b""
                sock.sendall(f"{method} /api/v1/operator/agents HTTP/1.1\r\n"
                             f"Host: x\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
                head = b""
                while b"\r\n\r\n" not in head:
                    chunk = sock.recv(1)
                    self.assertTrue(chunk, "the server closed before the headers")
                    head += chunk
                sock.close()
                closed.set()
                # The next request is served only after the failed one ended.
                status, _, _ = self.call("GET", "/api/v1/operator/agents")
                self.assertEqual(status, 200)

        text = log.getvalue()
        self.assertNotIn("Traceback", text)
        self.assertNotIn("ERROR", text)
        self.assertEqual(text.count("client closed the connection before the answer was complete"), 2)

    def raise_and_handle(self, failure):
        log = io.StringIO()
        with patch("sys.stderr", log):
            try:
                raise failure
            except Exception:
                self.server.handle_error(None, "")
        return log.getvalue()

    def test_each_hangup_error_is_one_line(self):
        for failure in (BrokenPipeError(32, "Broken pipe"), ConnectionResetError(104, "reset"),
                        ConnectionAbortedError(103, "aborted")):
            with self.subTest(type(failure).__name__):
                text = self.raise_and_handle(failure)
                self.assertEqual(text.count("\n"), 1)
                self.assertIn(type(failure).__name__, text)
                self.assertNotIn("Traceback", text)

    def test_other_errors_keep_the_traceback(self):
        for failure in (RuntimeError("boom"), OSError(5, "I/O error"), ValueError("bad")):
            with self.subTest(type(failure).__name__):
                text = self.raise_and_handle(failure)
                self.assertIn("Traceback", text)
                self.assertIn(type(failure).__name__, text)
                self.assertNotIn("client closed the connection", text)


class AlertingStatusTests(ApiTestCase):
    """GET /api/v1/operator/alerting/status (runtime B2): always 200 for a
    valid request, the file's condition in "evidence"."""

    TARGET = "/api/v1/operator/alerting/status"

    def write(self, data):
        alerts = Path(self.state) / "alerts"
        alerts.mkdir(exist_ok=True)
        (alerts / "channel-status.json").write_text(json.dumps(data))

    def test_evidence_over_the_socket(self):
        import test_alert_status_view as sample
        status, body = self.get(self.TARGET)
        self.assertEqual((status, body["alerting"]["evidence"], body["alerting"]["global"]),
                         (200, "missing", None))
        data = sample.source(generated_at=fx.NOW - 30, token="123456:secret-token")
        data["global"]["description"] = "Bad Request: chat -1004445556667"
        self.write(data)
        status, body = self.get(self.TARGET)
        self.assertEqual((status, body["alerting"]["evidence"], body["alerting"]["age_seconds"]),
                         (200, "fresh", 30))
        self.assertEqual(body["alerting"]["global"]["delivery"], "no_recent_failure")
        self.assertNotIn("secret-token", json.dumps(body))
        self.assertNotIn("4445556667", json.dumps(body))
        self.assertEqual(body, operator_api.route(OperatorView(self.state, now=fx.NOW),
                                                  self.TARGET)[1])
        self.write(sample.source(generated_at=fx.NOW - 121))
        _, body = self.get(self.TARGET)
        self.assertEqual((body["alerting"]["evidence"], body["alerting"]["generated_at"],
                          body["alerting"]["preferences"]), ("stale", fx.NOW - 121, None))
        self.write(sample.source(generated_at=fx.NOW + 6))
        self.assertEqual(self.get(self.TARGET)[1]["alerting"]["evidence"], "future")
        self.write({"schema": "other"})
        self.assertEqual(self.get(self.TARGET)[1]["alerting"]["evidence"], "invalid")

    def test_request_validation_is_unchanged(self):
        self.assertEqual(self.get(self.TARGET + "?verbose=1")[0], 400)
        self.assertEqual(self.get(self.TARGET + "?")[0], 200)
        self.assertEqual(self.get("/api/v1/operator/alerting")[0], 404)
        self.assertEqual(self.get("/api/v1/operator/alerting/status/x")[0], 404)
        for method in ("POST", "PUT", "DELETE"):
            status, body, _ = self.call(method, self.TARGET, body=b"{}",
                                        headers={"Content-Type": "application/json"})
            self.assertEqual((status, body["error"]["code"]), (405, "method_not_allowed"))


class EntryPointTests(unittest.TestCase):

    def test_service_start_and_sigterm_stop(self):
        """The real entry point, as the service will run it: listens on
        the configured socket and removes it when stopped with SIGTERM."""
        import signal
        import subprocess
        import time

        with tempfile.TemporaryDirectory() as temp:
            state = fx.build(temp)
            sock = Path(temp) / "op.sock"
            env = dict(os.environ, INFRAGUARD_MASTER_STATE_DIR=str(state),
                       INFRAGUARD_MASTER_CONFIG_FILE=str(Path(temp) / "none"),
                       INFRAGUARD_OPERATOR_SOCKET=str(sock))
            process = subprocess.Popen([sys.executable, str(ROOT / "master" / "operator_api.py")],
                                       env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            try:
                for _ in range(50):
                    if sock.exists():
                        break
                    time.sleep(0.1)
                self.assertTrue(stat.S_ISSOCK(os.stat(sock).st_mode))
            finally:
                process.send_signal(signal.SIGTERM)
                output = process.communicate(timeout=10)[0].decode()

            self.assertEqual(process.returncode, 0, output)
            self.assertFalse(sock.exists())

    def test_restart_after_sigkill(self):
        """A killed server leaves a stale socket; the kernel releases its
        lock, so the next start reclaims the socket without manual work."""
        import signal
        import subprocess
        import time

        with tempfile.TemporaryDirectory() as temp:
            state = fx.build(temp)
            sock = Path(temp) / "op.sock"
            env = dict(os.environ, INFRAGUARD_MASTER_STATE_DIR=str(state),
                       INFRAGUARD_MASTER_CONFIG_FILE=str(Path(temp) / "none"),
                       INFRAGUARD_OPERATOR_SOCKET=str(sock))
            process = subprocess.Popen([sys.executable, str(ROOT / "master" / "operator_api.py")],
                                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(50):
                if sock.exists():
                    break
                time.sleep(0.1)
            process.send_signal(signal.SIGKILL)
            process.wait(timeout=10)
            self.assertTrue(stat.S_ISSOCK(os.stat(sock).st_mode))  # left behind

            server = operator_api.OperatorServer(str(sock), state)
            try:
                self.assertEqual(operator_api.identity(os.lstat(sock)), server.socket_identity)
            finally:
                server.server_close()


if __name__ == "__main__":
    unittest.main()
