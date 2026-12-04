"""Panel-local domain setup Save and configured-domains read
(master/panel/domain_writes.py through master/panel/app.py).

A live loopback panel per test, with the real domain_setup_save backend
and the real dispatcher. Every configuration and state path is a temporary
directory; refused requests are proven to write nothing and never reach
the operator socket.

    python3 -m unittest tests.test_panel_domain_save -v
"""

import fcntl
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))
sys.path.insert(0, str(ROOT / "master" / "panel"))
sys.path.insert(0, str(ROOT / "tests"))

import app as panel_app  # noqa: E402
import auth  # noqa: E402
import domain_setup_save  # noqa: E402
import domain_writes  # noqa: E402
import panel_gateway  # noqa: E402
from test_panel_auth import (  # noqa: E402
    FAST, HOST, ORIGIN, PASSWORD, USER, Clock, PanelCase, Upstream)

SAVE = domain_writes.SAVE_PATH
STATE = domain_writes.STATE_PATH
EXAMPLE = json.loads((ROOT / "domain-monitor" / "domains.example.json").read_text())
RID = "panel-req-000000000001"


def envelope(domain="example.com", request_id=RID, revision=0, **draft):
    draft = {"domain": domain, "notifications": {"channel": "none"}, **draft}
    return json.dumps({"request_id": request_id, "expected_revision": revision,
                       "draft": draft}).encode()


class SaveCase(PanelCase):
    """PanelCase with saving enabled on temporary paths."""

    enabled = True

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.etc = self.root / "etc"
        self.state_dir = self.root / "state"
        self.etc.mkdir()
        self.state_dir.mkdir()
        self.config = self.etc / "domains.json"
        quiet = patch.object(domain_setup_save, "log_error")
        quiet.start()
        self.addCleanup(quiet.stop)
        self.upstream = Upstream(self.root / "operator.sock")
        self.addCleanup(self.upstream.close)
        self.clock = Clock()
        writer = (domain_writes.DomainWriter(str(self.config), str(self.state_dir))
                  if self.enabled else domain_writes.DomainWriter())
        stored = auth.parse_hash(auth.hash_password(PASSWORD, **FAST))
        self.app = panel_app.PanelApp(
            ORIGIN, USER, stored, panel_gateway.PanelGateway(self.upstream.path, timeout=5),
            sessions=auth.SessionStore(idle_timeout=600, lifetime=3600, clock=self.clock),
            throttle=auth.LoginThrottle(per_client=3, overall=10, window=300, clock=self.clock),
            allow_http_origin=True, body_deadline=self.body_deadline, writer=writer)
        self.server = panel_app.PanelServer(("127.0.0.1", 0), self.app, None)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    # -- helpers -------------------------------------------------------------

    def save(self, token, csrf, body=None, origin=ORIGIN, extra=(), path=SAVE):
        headers = [("Content-Type", "application/json")]
        if origin is not None:
            headers.append(("Origin", origin))
        if csrf is not None:
            headers.append((panel_app.CSRF_HEADER, csrf))
        status, headers, data = self.call("POST", path, envelope() if body is None else body,
                                          headers + list(extra), token=token)
        return status, headers, json.loads(data)

    def state(self, token, path=STATE, method="GET", extra=()):
        status, headers, data = self.call(method, path, headers=extra, token=token)
        return status, headers, json.loads(data) if data else None

    def files(self):
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")
                      if p.name != "operator.sock")

    def assert_nothing_written(self):
        self.assertEqual(self.files(), ["etc", "state"])
        self.assertEqual(self.upstream.requests, [])

    def events(self):
        path = self.state_dir / domain_setup_save.JOURNAL_FILE
        return [json.loads(line) for line in path.read_text().splitlines()]


# ----------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------

class Configuration(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def load(self, **extra):
        path = self.root / "panel.json"
        path.write_text(json.dumps({"origin": "https://panel.example", "credentials": "/c",
                                    "tls_cert": "/c", "tls_key": "/k", **extra}))
        return panel_app.load_config(path)

    def test_saving_is_disabled_by_default(self):
        config = self.load()
        self.assertIsNone(config["domain_config"])
        self.assertIsNone(config["domain_state_dir"])
        self.assertFalse(domain_writes.DomainWriter(None, None).enabled)

    def test_paths_must_be_given_together_absolute_and_normalized(self):
        self.load(domain_config="/etc/infraguard/domains.json",
                  domain_state_dir="/var/lib/infraguard/domain-setup")
        for extra in ({"domain_config": "/etc/x/domains.json"},
                      {"domain_state_dir": "/var/lib/x"},
                      {"domain_config": "domains.json", "domain_state_dir": "/var/lib/x"},
                      {"domain_config": "/etc/../x.json", "domain_state_dir": "/var/lib/x"},
                      {"domain_config": "/etc/x//y.json", "domain_state_dir": "/var/lib/x"},
                      {"domain_config": "//etc/x.json", "domain_state_dir": "/var/lib/x"},
                      {"domain_config": "/etc/x.json", "domain_state_dir": "/"},
                      {"domain_config": "/s/domains.json", "domain_state_dir": "/s"},
                      {"domain_config": 5, "domain_state_dir": "/var/lib/x"}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.load(**extra)

    def test_writer_refuses_missing_or_linked_directories(self):
        (self.root / "etc").mkdir()
        (self.root / "link").symlink_to(self.root / "etc")
        with self.assertRaises(ValueError):
            domain_writes.DomainWriter(str(self.root / "etc/domains.json"), str(self.root / "missing"))
        with self.assertRaises(ValueError):
            domain_writes.DomainWriter(str(self.root / "etc/domains.json"), str(self.root / "link"))
        with self.assertRaises(ValueError):
            domain_writes.DomainWriter(str(self.root / "nowhere/domains.json"), str(self.root / "etc"))

    def test_read_only_harness_has_no_panel_routes(self):
        gateway = panel_gateway.PanelGateway(str(self.root / "none.sock"), origins={ORIGIN})
        for method, path in (("GET", STATE), ("POST", SAVE)):
            status, _, data = gateway.handle(method, path, [("Origin", ORIGIN)])
            self.assertIn(status, (404, 405), (method, path))
            self.assertIn("error", json.loads(data))


# ----------------------------------------------------------------------
# Refusals: nothing is read, written or forwarded
# ----------------------------------------------------------------------

class Refusals(SaveCase):

    def test_anonymous_save_and_state_refused(self):
        self.refused_without_body([("Origin", ORIGIN)], 401, path=SAVE)
        status, _, body = self.save(None, "x" * 43)
        self.assertEqual((status, body["error"]["code"]), (401, "unauthenticated"))
        self.assertEqual(self.state(None)[0], 401)
        self.assert_nothing_written()

    def test_cross_origin_save_refused_before_body(self):
        token, csrf = self.session()
        cookie = ("Cookie", f"{panel_app.COOKIE}={token}")
        for extra in ([], [("Origin", "https://evil.example")], [("Origin", "null")],
                      [("Origin", ORIGIN), ("Origin", ORIGIN)],
                      [("Origin", ORIGIN), ("Sec-Fetch-Site", "cross-site")]):
            with self.subTest(extra=extra):
                self.refused_without_body([cookie, (panel_app.CSRF_HEADER, csrf), *extra], 403, path=SAVE)
        self.assert_nothing_written()

    def test_missing_or_wrong_csrf_refused_before_body(self):
        token, csrf = self.session()
        _, other = self.session()
        base = [("Cookie", f"{panel_app.COOKIE}={token}"), ("Origin", ORIGIN)]
        for extra in ([], [(panel_app.CSRF_HEADER, "")], [(panel_app.CSRF_HEADER, other)],
                      [(panel_app.CSRF_HEADER, csrf), (panel_app.CSRF_HEADER, csrf)]):
            with self.subTest(extra=extra):
                self.refused_without_body([*base, *extra], 403, path=SAVE)
        status, _, body = self.save(token, None)
        self.assertEqual((status, body["error"]["code"]), (403, "csrf_failed"))
        self.assert_nothing_written()

    def test_framing_size_path_and_method(self):
        token, csrf = self.session()
        self.assertEqual(self.save(token, csrf, path=SAVE + "?x=1")[0], 400)
        self.assertEqual(self.save(token, csrf, body=b"x" * (domain_writes.MAX_SAVE_BYTES + 1))[0], 413)
        status, _, _ = self.call("POST", SAVE, envelope(), [
            ("Origin", ORIGIN), (panel_app.CSRF_HEADER, csrf), ("Content-Type", "text/plain")],
            token=token)
        self.assertEqual(status, 415)
        status, _, _ = self.call("POST", SAVE, envelope(), [
            ("Origin", ORIGIN), (panel_app.CSRF_HEADER, csrf), ("Content-Type", "application/json"),
            ("Transfer-Encoding", "chunked")], token=token)
        self.assertEqual(status, 400)
        status, headers, _ = self.state(token, path=SAVE)
        self.assertEqual((status, headers["allow"]), (405, ["POST"]))
        self.assertEqual(self.state(token, path="/api/v1/panel/other")[0], 404)
        self.assert_nothing_written()

    def test_body_shape_refused_and_actor_never_from_json(self):
        token, csrf = self.session()
        good = json.loads(envelope())
        bodies = [
            b"not json",
            b"[]",
            b'{"request_id":"a","request_id":"b","expected_revision":0,"draft":{}}',
            json.dumps({**good, "actor": {"user": "mallory", "via": "panel"}}).encode(),
            json.dumps({**good, "request_id": "short"}).encode(),
            json.dumps({**good, "expected_revision": -1}).encode(),
            json.dumps({**good, "expected_revision": True}).encode(),
            json.dumps({**good, "draft": "example.com"}).encode(),
            json.dumps({"request_id": RID, "expected_revision": 0}).encode(),
        ]
        for body in bodies:
            with self.subTest(body=body[:60]):
                status, _, answer = self.save(token, csrf, body=body)
                self.assertEqual((status, answer["error"]["code"]), (400, "invalid_request"))
        self.assert_nothing_written()

    def test_trickled_body_hits_the_deadline_without_writing(self):
        self.app.body_deadline = 0.5
        token, csrf = self.session()
        body = envelope()
        raw = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        try:
            raw.sendall("\r\n".join([
                f"POST {SAVE} HTTP/1.1", f"Host: {HOST}", f"Origin: {ORIGIN}",
                f"Cookie: {panel_app.COOKIE}={token}", f"{panel_app.CSRF_HEADER}: {csrf}",
                "Content-Type: application/json", f"Content-Length: {len(body)}", "", ""
            ]).encode() + body[:5])
            raw.settimeout(5)
            answer = raw.recv(65536)
        finally:
            raw.close()
        self.assertTrue(answer.startswith(b"HTTP/1.0 408 "), answer[:80])
        self.assert_nothing_written()


class Disabled(SaveCase):

    enabled = False

    def test_state_says_disabled_and_save_is_refused(self):
        token, csrf = self.session()
        status, _, body = self.state(token)
        self.assertEqual((status, body), (200, {"api_version": "1", "saving": False,
                                                "revision": None, "domains": []}))
        self.refused_without_body([("Cookie", f"{panel_app.COOKIE}={token}"), ("Origin", ORIGIN),
                                   (panel_app.CSRF_HEADER, csrf)], 403, path=SAVE)
        status, _, body = self.save(token, csrf)
        self.assertEqual((status, body["error"]["code"]), (403, "saving_disabled"))
        self.assert_nothing_written()


# ----------------------------------------------------------------------
# Saving and the configured-domains read
# ----------------------------------------------------------------------

class Saving(SaveCase):

    def test_state_before_any_save(self):
        token, _ = self.session()
        status, headers, body = self.state(token)
        self.assertEqual((status, body), (200, {"api_version": "1", "saving": True,
                                                "revision": 0, "domains": []}))
        self.assertEqual(headers["cache-control"], ["no-store"])

    def test_saved_then_duplicate_then_listed(self):
        token, csrf = self.session()
        status, _, body = self.save(token, csrf)
        self.assertEqual(status, 200, body)
        self.assertEqual({k: body["save"][k] for k in ("status", "saved", "domain", "revision", "audit")},
                         {"status": "saved", "saved": True, "domain": "example.com",
                          "revision": 1, "audit": "recorded"})
        self.assertNotIn("error", body)
        self.assertEqual(json.loads(self.config.read_text())["domains"][0]["domain"], "example.com")
        # The actor is the session's user, as the panel, never from the body.
        self.assertEqual(self.events()[0]["actor"], {"user": USER, "uid": None, "via": "panel"})

        status, _, again = self.save(token, csrf)                 # an uncertain retry
        self.assertEqual((status, again["save"]["status"], again["save"]["revision"]),
                         (200, "duplicate", 1))
        self.assertEqual(json.loads(self.config.read_text())["revision"], 1)

        status, _, listed = self.state(token)
        self.assertEqual((status, listed), (200, {"api_version": "1", "saving": True,
                                                  "revision": 1, "domains": ["example.com"]}))
        self.assertEqual(self.upstream.requests, [], "the save never uses the operator socket")

    def test_state_lists_names_only_never_the_raw_configuration(self):
        broken = dict(EXAMPLE, domains=EXAMPLE["domains"] + [{"domain": "Not A Domain"}, "x"])
        self.config.write_text(json.dumps(broken))
        token, _ = self.session()
        status, _, body = self.state(token)
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {"api_version", "saving", "revision", "domains"})
        self.assertEqual(body["revision"], EXAMPLE.get("revision", 0))
        self.assertEqual(body["domains"], sorted(d["domain"] for d in EXAMPLE["domains"]))
        for status_code, extra in ((400, {"path": STATE + "?x=1"}), (405, {"method": "POST"})):
            self.assertEqual(self.state(token, **extra)[0], status_code)

    def test_unreadable_configuration_is_503_for_both(self):
        self.config.write_text("{not json")
        token, csrf = self.session()
        self.assertEqual(self.state(token)[2]["error"]["code"], "config_unreadable")
        status, _, body = self.save(token, csrf)
        self.assertEqual((status, body["error"]["code"]), (503, "config_unreadable"))
        self.assertEqual(self.config.read_text(), "{not json")

    def test_stale_revision_and_existing_domain_are_conflicts(self):
        token, csrf = self.session()
        self.assertEqual(self.save(token, csrf)[0], 200)
        status, _, body = self.save(token, csrf, envelope("other.com", "panel-req-000000000002", 0))
        self.assertEqual((status, body["error"]["code"], body["save"]["current_revision"]),
                         (409, "stale_revision", 1))
        status, _, body = self.save(token, csrf, envelope("example.com", "panel-req-000000000003", 1))
        self.assertEqual((status, body["error"]["code"]), (409, "domain_exists"))
        status, _, body = self.save(token, csrf, envelope("other.com", RID, 1))
        self.assertEqual((status, body["error"]["code"]), (409, "request_reused"))
        self.assertEqual(json.loads(self.config.read_text())["revision"], 1)

    def test_concurrent_saves_from_one_revision_one_wins(self):
        token, csrf = self.session()
        results = {}

        def run(name, rid):
            results[name] = self.save(token, csrf, envelope(name, rid, 0))[:3:2]

        threads = [threading.Thread(target=run, args=("alpha.com", "panel-req-0000000000a1")),
                   threading.Thread(target=run, args=("bravo.com", "panel-req-0000000000b1"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        statuses = sorted((status, body.get("error", {}).get("code")) for status, body in results.values())
        self.assertEqual(statuses[0], (200, None), results)
        self.assertIn(statuses[1], ((409, "stale_revision"), (503, "busy")), results)
        self.assertEqual(json.loads(self.config.read_text())["revision"], 1)

    def test_busy_lock_is_503_with_retry_after(self):
        token, csrf = self.session()
        fd = os.open(self.state_dir / domain_setup_save.LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with patch.object(domain_setup_save, "LOCK_WAIT", 0.2):
            status, headers, body = self.save(token, csrf)
        self.assertEqual((status, body["error"]["code"], headers["retry-after"]), (503, "busy", ["2"]))
        self.assertFalse(self.config.exists())

    def test_pending_then_retry_with_the_same_request(self):
        token, csrf = self.session()
        with patch.object(domain_setup_save, "_replace_config", side_effect=OSError("disk")):
            status, _, body = self.save(token, csrf)
        self.assertEqual((status, body["save"]["status"], body["error"]["code"]),
                         (202, "pending", "commit_unconfirmed"))
        status, _, body = self.save(token, csrf)
        self.assertEqual((status, body["save"]["status"], body["save"]["revision"]), (200, "saved", 1))

    def test_invalid_draft_and_telegram_are_422_and_write_nothing(self):
        token, csrf = self.session()
        status, _, body = self.save(token, csrf, envelope("not a domain"))
        self.assertEqual((status, body["error"]["code"]), (422, "invalid_draft"))
        self.assertTrue(body["save"]["errors"]["domain"])
        telegram = envelope(notifications={"channel": "telegram", "destination": "-1001234567890"})
        status, _, body = self.save(token, csrf, telegram)
        self.assertEqual(status, 422)
        self.assertIn("Telegram cannot be saved", " ".join(body["save"]["errors"]["notifications"]))
        self.assertFalse(self.config.exists())

    def test_unexpected_backend_failure_is_500_and_retryable(self):
        token, csrf = self.session()
        with patch.object(domain_setup_save, "save", side_effect=RuntimeError("bug")):
            status, _, body = self.save(token, csrf)
        self.assertEqual((status, body["error"]["code"]), (500, "save_failed"))
        self.assertEqual(self.save(token, csrf)[0], 200)


class StatusMapping(unittest.TestCase):

    def test_every_backend_status_maps(self):
        base = {"saved": False, "code": None, "message": None, "errors": {}, "domain": "a.com",
                "revision": None, "current_revision": None, "audit": None}
        expect = {"saved": 200, "duplicate": 200, "pending": 202, "invalid": 422,
                  "conflict": 409, "busy": 503, "unavailable": 503}
        for name, code in expect.items():
            result = dict(base, status=name, saved=name in ("saved", "duplicate"))
            status, body, _ = domain_writes.answer(result)
            self.assertEqual(status, code, name)
            self.assertEqual("error" in body, not result["saved"], name)


if __name__ == "__main__":
    unittest.main()
