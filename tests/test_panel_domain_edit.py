"""Panel-local edit of a saved domain (master/panel/domain_writes.py through
master/panel/app.py): GET .../setup/entry/<domain> and POST .../setup/update.

A live loopback panel per test with the real backend and dispatcher; every
path is temporary. Refused requests are proven to write nothing.

    python3 -m unittest tests.test_panel_domain_edit -v
"""

import copy
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))
sys.path.insert(0, str(ROOT / "master" / "panel"))
sys.path.insert(0, str(ROOT / "tests"))

import app as panel_app  # noqa: E402
import domain_setup_save  # noqa: E402
import domain_setup_update  # noqa: E402
import domain_writes  # noqa: E402
from test_panel_auth import ORIGIN, USER  # noqa: E402
from test_panel_domain_save import SaveCase  # noqa: E402

UPDATE = domain_writes.UPDATE_PATH
ENTRY = domain_writes.ENTRY_PREFIX
RID = "panel-upd-000000000001"
RICH = {"domain": "example.com", "include_www": True, "marker": "Hidden Marker Text",
        "require_http_redirect": True, "require_www_redirect": False, "dkim_selectors": ["s1"]}
CONFIG = {"schema": "infraguard.domain-config", "schema_version": 1, "revision": 2,
          "timezone": "UTC", "probe_label": "lab-1", "domains": [{"domain": "other.com"}, RICH]}


def edit(draft, domain="example.com", request_id=RID, revision=2, **extra):
    return json.dumps({"request_id": request_id, "expected_revision": revision,
                       "domain": domain, "draft": draft, **extra}).encode()


class EditCase(SaveCase):
    def setUp(self):
        super().setUp()
        self.config.write_text(json.dumps(CONFIG, indent=2) + "\n")
        self.before = self.config.read_bytes()
        self.logged = []
        real = panel_app.PanelHandler.log_message

        def log(handler, fmt, *args):
            self.logged.append(fmt % args)
            real(handler, fmt, *args)

        logging = patch.object(panel_app.PanelHandler, "log_message", log)
        logging.start()
        self.addCleanup(logging.stop)

    def entry(self, token, domain="example.com", method="GET"):
        status, _, body = self.state(token, path=ENTRY + domain, method=method)
        return status, body

    def draft(self, token, **changes):
        status, body = self.entry(token)
        self.assertEqual(status, 200, body)
        draft = copy.deepcopy(body["draft"])
        for name, value in changes.items():
            draft["checks"][name].update(value)
        return draft

    def update(self, token, csrf, body, path=UPDATE):
        return self.save(token, csrf, body=body, path=path)

    def assert_unchanged(self):
        self.assertEqual(self.config.read_bytes(), self.before)
        self.assertEqual(self.upstream.requests, [])


class Refusals(EditCase):
    def test_anonymous_entry_and_update(self):
        self.assertEqual(self.entry(None)[0], 401)
        self.refused_without_body([("Origin", ORIGIN)], 401, path=UPDATE)
        self.assert_unchanged()

    def test_cross_origin_and_csrf_refused_before_body(self):
        token, csrf = self.session()
        cookie = ("Cookie", f"{panel_app.COOKIE}={token}")
        for extra in ([("Origin", "https://evil.example"), (panel_app.CSRF_HEADER, csrf)],
                      [("Origin", ORIGIN), ("Sec-Fetch-Site", "cross-site"),
                       (panel_app.CSRF_HEADER, csrf)],
                      [("Origin", ORIGIN)],
                      [("Origin", ORIGIN), (panel_app.CSRF_HEADER, "x" * 43)]):
            with self.subTest(extra=extra):
                self.refused_without_body([cookie, *extra], 403, path=UPDATE)
        self.assert_unchanged()

    def test_body_shape_and_framing(self):
        token, csrf = self.session()
        good = json.loads(edit({"domain": "example.com"}))
        bodies = [b"[]",
                  b'{"request_id":"a","request_id":"b","expected_revision":2,'
                  b'"domain":"example.com","draft":{}}',
                  json.dumps({**good, "actor": {"user": "mallory", "via": "panel"}}).encode(),
                  json.dumps({k: v for k, v in good.items() if k != "domain"}).encode(),
                  json.dumps({**good, "domain": "Example.com"}).encode(),
                  json.dumps({**good, "domain": 5}).encode()]
        for body in bodies:
            with self.subTest(body=body[:60]):
                status, _, answer = self.update(token, csrf, body)
                self.assertEqual((status, answer["error"]["code"]), (400, "invalid_request"))
        self.assertEqual(self.update(token, csrf, edit({}), path=UPDATE + "?x=1")[0], 400)
        oversize = b"x" * (domain_writes.MAX_SAVE_BYTES + 1)
        self.assertEqual(self.update(token, csrf, oversize)[0], 413)
        status, headers, _ = self.state(token, path=UPDATE)
        self.assertEqual((status, headers["allow"]), (405, ["POST"]))
        self.assert_unchanged()

    def test_entry_path_and_method(self):
        token, _ = self.session()
        for domain in ("Example.com", "example.com/", "example.com?x=1", "", "a/b.com",
                       "example%2ecom", "www.example.org"):
            with self.subTest(domain=domain):
                self.assertEqual(self.entry(token, domain)[0], 400)
        for method in ("POST", "DELETE"):
            status, headers, _ = self.state(token, path=ENTRY + "example.com", method=method)
            self.assertEqual((status, headers["allow"]), (405, ["GET"]), method)


class Disabled(EditCase):
    enabled = False

    def test_entry_and_update_refused(self):
        token, csrf = self.session()
        status, body = self.entry(token)
        self.assertEqual((status, body["error"]["code"]), (403, "saving_disabled"))
        status, _, body = self.update(token, csrf, edit({"domain": "example.com"}))
        self.assertEqual((status, body["error"]["code"]), (403, "saving_disabled"))
        self.assert_unchanged()


class Editing(EditCase):
    def test_entry_snapshot_shape(self):
        token, _ = self.session()
        status, body = self.entry(token)
        self.assertEqual(status, 200, body)
        self.assertEqual(set(body), {"api_version", "revision", "timezone", "other_domains",
                                     "draft", "preserved"})
        self.assertEqual((body["revision"], body["timezone"], body["other_domains"]), (2, "UTC", 1))
        self.assertEqual(set(body["draft"]),
                         {"domain", "include_www", "timezone", "checks", "notifications"})
        self.assertEqual(len(body["draft"]["checks"]), 6)
        self.assertEqual(body["preserved"], {"marker": True, "require_http_redirect": True,
                                             "require_www_redirect": False, "dkim_selectors": 1})
        self.assertNotIn("Hidden Marker Text", json.dumps(body))

    def test_entry_missing_and_unreadable(self):
        token, _ = self.session()
        status, body = self.entry(token, "absent.com")
        self.assertEqual((status, body["error"]["code"]), (404, "domain_missing"))
        self.config.write_text(json.dumps(dict(CONFIG, domains=[RICH, RICH])))
        status, body = self.entry(token)
        self.assertEqual((status, body["error"]["code"]), (503, "config_unreadable"))

    def test_unknown_saved_check_field_is_503_for_entry_and_update(self):
        token, csrf = self.session()
        draft = self.draft(token, tls={"schedule": "5 * * * *"})
        checks = {"tls": {"enabled": True, "schedule": "0 * * * *", "timeout": 5}}
        self.config.write_text(json.dumps(dict(CONFIG, domains=[dict(RICH, checks=checks)])))
        self.before = self.config.read_bytes()
        status, body = self.entry(token)
        self.assertEqual((status, body["error"]["code"]), (503, "config_unreadable"))
        status, _, body = self.update(token, csrf, edit(draft))
        self.assertEqual((status, body["error"]["code"]), (503, "config_unreadable"))
        self.assert_unchanged()
        journal = self.state_dir / domain_setup_save.JOURNAL_FILE
        self.assertEqual(journal.read_bytes(), b"")

    def test_edit_saved_duplicate_and_audited_as_session_user(self):
        token, csrf = self.session()
        draft = self.draft(token, tls={"schedule": "5 * * * *"}, mail_dns={"enabled": False})
        status, _, body = self.update(token, csrf, edit(draft))
        self.assertEqual((status, body["save"]["status"], body["save"]["revision"]),
                         (200, "saved", 3), body)
        saved = json.loads(self.config.read_text())
        self.assertEqual(saved["domains"][0], {"domain": "other.com"})
        self.assertEqual({k: saved["domains"][1][k] for k in RICH}, RICH)
        self.assertEqual(saved["domains"][1]["checks"]["tls"]["schedule"], "5 * * * *")
        events = self.events()
        self.assertEqual({(e["op"], e["actor"]["user"], e["actor"]["via"]) for e in events},
                         {("update", USER, "panel")})
        self.assertIn(f"domain update saved for example.com by {USER}", self.logged)

        status, _, again = self.update(token, csrf, edit(draft))
        self.assertEqual((status, again["save"]["status"], again["save"]["revision"]),
                         (200, "duplicate", 3))
        status, body = self.entry(token)
        self.assertEqual((body["revision"], body["draft"]), (3, draft))

    def test_status_mapping(self):
        token, csrf = self.session()
        draft = self.draft(token, tls={"schedule": "5 * * * *"})
        cases = (
            (edit(dict(draft, domain="absent.com"), domain="absent.com",
                  request_id="panel-upd-000000000002"), 404, "domain_missing"),
            (edit(draft, revision=1, request_id="panel-upd-000000000003"), 409, "stale_revision"),
            (edit(dict(draft, domain="other.com"), request_id="panel-upd-000000000004"),
             422, "domain_immutable"),
            (edit(self.draft(token), request_id="panel-upd-000000000005"), 422, "no_changes"),
            (edit({"domain": "example.com"}, request_id="panel-upd-000000000006"),
             422, "invalid_draft"),
        )
        for body, status, code in cases:
            with self.subTest(code=code):
                got, _, answer = self.update(token, csrf, body)
                self.assertEqual((got, answer["error"]["code"]), (status, code), answer)
        self.assert_unchanged()

    def test_pending_then_retry(self):
        token, csrf = self.session()
        draft = self.draft(token, tls={"schedule": "5 * * * *"})
        with patch.object(domain_setup_save, "_replace_config", side_effect=OSError("disk")):
            status, _, body = self.update(token, csrf, edit(draft))
        self.assertEqual((status, body["error"]["code"]), (202, "commit_unconfirmed"))
        status, _, body = self.update(token, csrf, edit(draft))
        self.assertEqual((status, body["save"]["status"]), (200, "saved"))

    def test_unexpected_failure_is_500(self):
        token, csrf = self.session()
        with patch.object(domain_setup_update, "update", side_effect=RuntimeError("bug")):
            status, _, body = self.update(token, csrf, edit({"domain": "example.com"}))
        self.assertEqual((status, body["error"]["code"]), (500, "save_failed"))
        self.assert_unchanged()


if __name__ == "__main__":
    unittest.main()
