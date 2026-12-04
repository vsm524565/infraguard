"""Panel-local notification settings (master/panel/domain_notifications_api.py
through master/panel/app.py): GET and POST
/api/v1/panel/domains/<domain>/notifications. Phase A: saved, not used.

A live loopback panel per test with the real store; every path is
temporary and nothing sends.

    python3 -m unittest tests.test_panel_domain_notifications -v
"""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))
sys.path.insert(0, str(ROOT / "master" / "panel"))
sys.path.insert(0, str(ROOT / "tests"))

import alert_status_view  # noqa: E402
import app as panel_app  # noqa: E402
import panel_gateway  # noqa: E402
import test_alert_status_view as sample  # noqa: E402
import domain_notifications as store  # noqa: E402
import domain_notifications_api as api  # noqa: E402
from test_panel_auth import ORIGIN, USER  # noqa: E402
from test_panel_domain_save import SaveCase  # noqa: E402

PATH = api.PREFIX + "example.com" + api.SUFFIX
RID = "panel-note-0000000001"
CHAT = "-1005558887890"
CONFIG = {"schema": "infraguard.domain-config", "schema_version": 1, "revision": 2,
          "timezone": "UTC", "domains": [{"domain": "example.com"}, {"domain": "other.com"}]}


def body(action="replace", chat_id=CHAT, mode="telegram", request_id=RID, revision=0, **extra):
    destination = {"action": action}
    if chat_id is not None and action == "replace":
        destination["chat_id"] = chat_id
    return json.dumps({"request_id": request_id, "expected_revision": revision,
                       "settings": {"mode": mode, "connection": "default",
                                    "destination": destination}, **extra}).encode()


class NotifyCase(SaveCase):
    def setUp(self):
        super().setUp()
        self.config.write_text(json.dumps(CONFIG))
        self.store = self.state_dir / store.STORE_DIR / store.STORE_FILE
        self.logged = []
        real = panel_app.PanelHandler.log_message

        def log(handler, fmt, *args):
            self.logged.append(fmt % args)
            real(handler, fmt, *args)

        logging = patch.object(panel_app.PanelHandler, "log_message", log)
        logging.start()
        self.addCleanup(logging.stop)

    def get(self, token, path=PATH, method="GET"):
        status, headers, data = self.call(method, path, token=token)
        return status, headers, json.loads(data) if data else None

    def post(self, token, csrf, data, path=PATH, extra=()):
        status, _, answer = self.save(token, csrf, body=data, path=path, extra=extra)
        return status, answer

    def assert_no_chat(self, *answers):
        for text in [json.dumps(a) for a in answers] + self.logged:
            self.assertNotIn(CHAT.lstrip("-"), text)


class Refusals(NotifyCase):
    def test_anonymous(self):
        self.assertEqual(self.get(None)[0], 401)
        self.refused_without_body([("Origin", ORIGIN)], 401, path=PATH)
        self.assertFalse(self.store.exists())

    def test_cross_origin_and_csrf_refused_before_body(self):
        token, csrf = self.session()
        cookie = ("Cookie", f"{panel_app.COOKIE}={token}")
        for extra in ([("Origin", "https://evil.example"), (panel_app.CSRF_HEADER, csrf)],
                      [("Origin", ORIGIN), ("Sec-Fetch-Site", "cross-site"),
                       (panel_app.CSRF_HEADER, csrf)],
                      [("Origin", ORIGIN)],
                      [("Origin", ORIGIN), (panel_app.CSRF_HEADER, "x" * 43)]):
            with self.subTest(extra=extra):
                self.refused_without_body([cookie, *extra], 403, path=PATH)
        self.assertFalse(self.store.parent.exists())

    def test_paths_and_methods(self):
        token, csrf = self.session()
        prefix = api.PREFIX
        for path, status in ((prefix + "Example.com" + api.SUFFIX, 400),
                             (prefix + "www.example.com/x" + api.SUFFIX, 404),
                             (prefix + "setup" + api.SUFFIX, 400),
                             (PATH + "?x=1", 400),
                             (prefix + "example.com" + api.SUFFIX + "/", 404)):
            with self.subTest(path=path):
                self.assertEqual(self.get(token, path)[0], status)
        status, headers, _ = self.get(token, method="PUT")
        self.assertEqual((status, headers["allow"]), (405, ["GET, POST"]))
        self.assertEqual(self.post(token, csrf, body(), path=PATH + "?x=1")[0], 400)
        self.assertFalse(self.store.exists())

    def test_body_shape_and_size(self):
        token, csrf = self.session()
        good = json.loads(body())
        bodies = [b"[]", b"{", json.dumps(dict(good, actor={"user": "root"})).encode(),
                  json.dumps(dict(good, token="secret")).encode(),
                  b'{"request_id": "a", "request_id": "b"}',
                  json.dumps(dict(good, request_id="short")).encode(),
                  json.dumps(dict(good, expected_revision="0")).encode()]
        for data in bodies:
            with self.subTest(data=data[:40]):
                status, answer = self.post(token, csrf, data)
                self.assertEqual((status, answer["error"]["code"]), (400, "invalid_request"))
        big = body(padding="x" * api.MAX_BODY_BYTES)
        self.assertEqual(self.post(token, csrf, big)[0], 413)
        status, answer = self.post(token, csrf, body(chat_id=-1005558887890))
        self.assertEqual((status, answer["error"]["code"]), (422, "invalid_settings"))
        self.assertFalse(self.store.exists())

    def test_missing_domain_and_unreadable_files(self):
        token, csrf = self.session()
        other = api.PREFIX + "absent.com" + api.SUFFIX
        self.assertEqual(self.get(token, other)[2]["error"]["code"], "domain_missing")
        status, answer = self.post(token, csrf, body(), path=other)
        self.assertEqual((status, answer["error"]["code"]), (404, "domain_missing"))
        self.store.parent.mkdir(exist_ok=True)
        self.store.write_text("{corrupt")
        for status, data in (self.get(token)[::2], self.post(token, csrf, body())):
            self.assertEqual((status, data["error"]["code"]), (503, "config_unreadable"))
        self.assertEqual(self.store.read_text(), "{corrupt")
        self.config.write_text("{corrupt")
        self.assertEqual(self.get(token)[2]["error"]["code"], "domains_unreadable")


class Disabled(NotifyCase):
    enabled = False

    def test_get_and_post_refused(self):
        token, csrf = self.session()
        status, _, answer = self.get(token)
        self.assertEqual((status, answer["error"]["code"]), (403, "saving_disabled"))
        status, answer = self.post(token, csrf, body())
        self.assertEqual((status, answer["error"]["code"]), (403, "saving_disabled"))


class Saving(NotifyCase):
    def test_no_preferences_shape(self):
        token, _ = self.session()
        status, headers, answer = self.get(token)
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], ["application/json"])
        self.assertEqual({k: v for k, v in answer.items() if k != "api_version"}, {
            "domain": "example.com", "revision": 0, "configured": False,
            "settings": {"mode": "inherit", "connection": "default"},
            "destination": {"kind": None, "masked": None, "verified": False},
            "destination_configured": False,
            "capabilities": {"modes": ["none", "telegram"], "connections": ["default"],
                             "destination_actions": ["keep", "global", "replace"],
                             "delivery_test": False},
            # The stand-in operator answers GETs with a domain list, which is
            # not a valid alerting status: evidence "invalid", nothing claimed.
            "runtime": {"integrated": True, "evidence": "invalid", "generated_at": None,
                        "age_seconds": None, "alerting_enabled": None, "adoption": "unknown",
                        "hold": None, "adopted_revision": None, "delivery": "unknown",
                        "reason": None, "failing_since": None, "dropped_at": None,
                        "queued": None, "earlier_queued": None}})

    def test_save_masks_and_audits_the_session_user(self):
        token, csrf = self.session()
        status, saved = self.post(token, csrf, body())
        self.assertEqual((status, saved["save"]["status"], saved["save"]["revision"]),
                         (200, "saved", 1))
        _, _, read = self.get(token)
        self.assertEqual((read["revision"], read["configured"], read["settings"]["mode"]),
                         (1, True, "telegram"))
        self.assertEqual(read["destination"],
                         {"kind": "chat", "masked": "***7890", "verified": False})
        self.assertTrue(read["runtime"]["integrated"])   # capability only
        self.assertEqual(read["runtime"]["adoption"], "unknown")
        journal = self.store.parent / store.JOURNAL_FILE
        record = json.loads(journal.read_text().splitlines()[-1])
        self.assertEqual(record["actor"], {"user": USER, "uid": None, "via": "panel"})
        self.assertIn(f"domain notifications saved for example.com by {USER}", self.logged)
        self.assertEqual(json.loads(self.store.read_text())["domains"]["example.com"]
                         ["destination"]["chat_id"], CHAT)
        self.assert_no_chat(saved, read, journal.read_text())
        self.assertEqual(json.loads(self.config.read_text()), CONFIG)

    def test_status_mapping(self):
        token, csrf = self.session()
        self.assertEqual(self.post(token, csrf, body())[0], 200)
        status, answer = self.post(token, csrf, body())
        self.assertEqual((status, answer["save"]["status"]), (200, "duplicate"))
        cases = ((body(request_id="panel-note-0000000002"), 409, "stale_revision"),
                 (body(request_id=RID, revision=1, action="global"), 409, "request_reused"),
                 (body(request_id="panel-note-0000000003", revision=1, action="keep"),
                  422, "no_changes"),
                 (body(request_id="panel-note-0000000004", revision=1, mode="none",
                       action="global"), 422, "invalid_settings"))
        for data, expect, code in cases:
            with self.subTest(code=code):
                status, answer = self.post(token, csrf, data)
                self.assertEqual((status, answer["error"]["code"]), (expect, code))

    def test_destination_required_and_global(self):
        token, csrf = self.session()
        status, answer = self.post(token, csrf, body(action="keep"))
        self.assertEqual((status, answer["error"]["code"]), (422, "destination_required"))
        self.assertEqual(self.post(token, csrf, body(action="global"))[0], 200)
        destination = self.get(token)[2]["destination"]
        self.assertEqual(destination, {"kind": "global", "masked": None, "verified": False})

    def test_unexpected_failure_is_500_without_the_message(self):
        token, csrf = self.session()
        failure = ValueError(f"boom {CHAT}")
        with patch.object(store, "set_preferences", side_effect=failure), \
                patch.object(api.domain_setup_save, "log_error") as log:
            status, answer = self.post(token, csrf, body())
        self.assertEqual((status, answer["error"]["code"]), (500, "notifications_failed"))
        self.assertNotIn(CHAT, str(log.call_args_list))
        self.assert_no_chat(answer)


class RuntimeReview(NotifyCase):
    """B2 review round 1: the panel's read goes through the gateway's
    validation, so a forged projection is invalid evidence in the GET."""

    def test_forged_projection_is_invalid_in_the_get(self):
        from test_panel_gateway import FakeUpstream, http_reply
        token, csrf = self.session()
        self.post(token, csrf, body())
        good = alert_status_view.project(("ok", sample.source()), sample.T)
        for changes in ({"channels": ["4445556667"]}, {"generated_at": 10 ** 400}):
            upstream = FakeUpstream(self.root / f"forged-{len(changes)}-{id(changes)}.sock",
                                    http_reply(200, {"api_version": "1",
                                                     "alerting": dict(good, **changes)}))
            self.addCleanup(upstream.close)
            with patch.object(self.app.gateway, "socket_path", upstream.path), \
                    patch.object(api.time, "time", return_value=sample.T):
                status, _, answer = self.get(token)
            with self.subTest(changes=list(changes)):
                self.assertEqual((status, answer["runtime"]["evidence"],
                                  answer["runtime"]["adoption"]), (200, "invalid", "unknown"))
                self.assertNotIn("4445556667", json.dumps(answer))


class Runtime(NotifyCase):
    """The GET's runtime object (B2) from the operator API's alerting
    status, read through the gateway; never from alerts/ itself."""

    def projection(self, revision=1, current="failing"):
        data = sample.source()
        data["preferences"]["adopted"] = {"example.com": revision}
        data["domains"] = {"example.com": {
            "destination": "chat", "earlier_queued": 1,
            "current": {"delivery": current, "reason": None,
                        "failing_since": sample.T - 300 if current == "failing" else None,
                        "dropped_at": None, "queued": 2}}}
        return alert_status_view.project(("ok", data), sample.T)

    def read_at(self, token, alerting, now=sample.T + 10):
        with patch.object(self.app.gateway, "alerting_status", return_value=alerting), \
                patch.object(api.time, "time", return_value=now):
            status, _, answer = self.get(token)
        self.assertEqual(status, 200)
        return answer

    def test_current_adoption_and_attributed_delivery(self):
        token, csrf = self.session()
        self.assertEqual(self.post(token, csrf, body())[0], 200)
        answer = self.read_at(token, self.projection())
        self.assertEqual(answer["revision"], 1)                     # Settings Saved
        runtime = answer["runtime"]
        self.assertEqual({k: runtime[k] for k in ("integrated", "evidence", "age_seconds",
                                                  "adoption", "adopted_revision", "delivery",
                                                  "queued", "earlier_queued")},
                         {"integrated": True, "evidence": "fresh", "age_seconds": 10,
                          "adoption": "current", "adopted_revision": 1, "delivery": "failing",
                          "queued": 2, "earlier_queued": 1})
        self.assert_no_chat(answer)

    def test_pending_after_a_newer_save(self):
        token, csrf = self.session()
        self.post(token, csrf, body())
        self.post(token, csrf, body(request_id="panel-note-0000000002", revision=1,
                                    chat_id="-1005558881234"))
        runtime = self.read_at(token, self.projection(revision=1, current="ok"))["runtime"]
        self.assertEqual((runtime["adoption"], runtime["adopted_revision"], runtime["delivery"]),
                         ("pending", 1, "unknown"))   # old route's health is not claimed

    def test_panel_clock_lowers_fresh_evidence(self):
        token, csrf = self.session()
        self.post(token, csrf, body())
        runtime = self.read_at(token, self.projection(), now=sample.T + 121)["runtime"]
        self.assertEqual((runtime["evidence"], runtime["adoption"], runtime["delivery"],
                          runtime["generated_at"]), ("stale", "unknown", "unknown", sample.T))
        runtime = self.read_at(token, self.projection(), now=sample.T - 6)["runtime"]
        self.assertEqual((runtime["evidence"], runtime["age_seconds"]), ("future", None))

    def test_operator_failures_never_fail_the_get(self):
        token, csrf = self.session()
        self.post(token, csrf, body())
        with patch.object(self.app.gateway, "alerting_status", side_effect=RuntimeError(CHAT)), \
                patch.object(api.domain_setup_save, "log_error") as log:
            status, _, answer = self.get(token)
        self.assertEqual((status, answer["runtime"]["evidence"], answer["revision"]),
                         (200, "unavailable", 1))
        log.assert_called_once_with("panel alerting status raised RuntimeError")
        self.assert_no_chat(answer)
        silent = self.root / "silent.sock"
        import socket
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(silent))
        listener.listen(1)
        self.addCleanup(listener.close)
        with patch.object(self.app.gateway, "socket_path", str(silent)), \
                patch.object(panel_gateway, "RUNTIME_TIMEOUT", 0.3):
            status, _, answer = self.get(token)
        self.assertEqual((status, answer["runtime"]["evidence"],
                          answer["runtime"]["delivery"]), (200, "unavailable", "unknown"))

    def test_panel_never_reads_alerts_or_alerting_conf(self):
        for module in (api, panel_app):
            text = Path(module.__file__).read_text()
            for name in ("channel-status", "alerting.conf", "alerts/", "read_status",
                         "operator_body"):
                self.assertNotIn(name, text)


if __name__ == "__main__":
    unittest.main()
