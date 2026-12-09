"""Panel inventory import routes (master/panel/domain_import_api.py through app.py).

A live loopback panel per test with the real domain_import backend and
dispatcher; every path is a temporary directory. Inventories are the
observed lab fixtures (tests/fixtures/aapanel_inventory_111*.json); nothing
is resolved or probed.

    python3 -m unittest tests.test_panel_domain_import -v
"""

import json
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))
sys.path.insert(0, str(ROOT / "master" / "panel"))
sys.path.insert(0, str(ROOT / "tests"))

import app as panel_app  # noqa: E402
import domain_import_api as api  # noqa: E402
import domain_setup_save  # noqa: E402
from test_panel_auth import ORIGIN, USER  # noqa: E402
from test_panel_domain_save import SaveCase, envelope  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
EXAMPLE = json.loads((FIX / "aapanel_inventory_111_example.json").read_text())
TEST_TLD = json.loads((FIX / "aapanel_inventory_111.json").read_text())
COM = json.loads((FIX / "aapanel_inventory_111_com.json").read_text())
RID = "import-panel-0000001"


def add_body(selected, inventory=EXAMPLE, request_id=RID, **extra):
    return json.dumps({"request_id": request_id, "inventory": inventory,
                       "selected": selected, **extra}).encode()


class ImportCase(SaveCase):
    def post(self, token, csrf, path, body, origin=ORIGIN):
        return self.save(token, csrf, body=body, origin=origin, path=path)

    def preview(self, token, csrf, inventory=EXAMPLE):
        return self.post(token, csrf, api.PREVIEW_PATH, json.dumps({"inventory": inventory}).encode())

    def add(self, token, csrf, selected, **kw):
        inventory = kw.pop("inventory", EXAMPLE)
        return self.post(token, csrf, api.ADD_PATH, add_body(selected, inventory, **kw))

    def loaded(self):
        return json.loads(self.config.read_text())


class Refusals(ImportCase):
    def test_anonymous_and_cross_origin_and_csrf_are_refused_before_the_body(self):
        for path in (api.PREVIEW_PATH, api.ADD_PATH):
            self.refused_without_body([("Origin", ORIGIN)], 401, path=path)
        token, csrf = self.session()
        _, other = self.session()
        cookie = ("Cookie", f"{panel_app.COOKIE}={token}")
        for path in (api.PREVIEW_PATH, api.ADD_PATH):
            for extra in ([cookie, (panel_app.CSRF_HEADER, csrf)],
                          [cookie, (panel_app.CSRF_HEADER, csrf), ("Origin", "https://evil.example")],
                          [cookie, (panel_app.CSRF_HEADER, csrf), ("Origin", ORIGIN), ("Sec-Fetch-Site", "cross-site")],
                          [cookie, ("Origin", ORIGIN)],
                          [cookie, ("Origin", ORIGIN), (panel_app.CSRF_HEADER, other)]):
                with self.subTest(path=path, extra=extra):
                    self.refused_without_body(extra, 403, path=path)
        self.assert_nothing_written()

    def test_framing_size_path_and_method(self):
        token, csrf = self.session()
        for path in (api.PREVIEW_PATH, api.ADD_PATH):
            self.assertEqual(self.post(token, csrf, path + "?x=1", b"{}")[0], 400)
            self.assertEqual(self.post(token, csrf, path, b"x" * (api.MAX_BODY_BYTES + 1))[0], 413)
            status, headers, _ = self.state(token, path=path)
            self.assertEqual((status, headers["allow"]), (405, ["POST"]))
            status, _, _ = self.call("POST", path, b"{}", [
                ("Origin", ORIGIN), (panel_app.CSRF_HEADER, csrf), ("Content-Type", "text/plain")], token=token)
            self.assertEqual(status, 415)
        self.assert_nothing_written()

    def test_body_shape_and_actor_never_from_json(self):
        token, csrf = self.session()
        good = json.loads(add_body(["example.com"]))
        bodies = [b"not json", b"[]", b'{"inventory":{},"inventory":{}}',
                  json.dumps({**good, "actor": {"user": "mallory", "via": "panel"}}).encode(),
                  json.dumps({**good, "request_id": "short"}).encode(),
                  json.dumps({**good, "selected": "example.com"}).encode(),
                  json.dumps({k: v for k, v in good.items() if k != "selected"}).encode()]
        for body in bodies:
            with self.subTest(body=body[:50]):
                status, _, answer = self.post(token, csrf, api.ADD_PATH, body)
                self.assertEqual((status, answer["error"]["code"]), (400, "invalid_request"))
        status, _, answer = self.post(token, csrf, api.PREVIEW_PATH,
                                      json.dumps({"inventory": EXAMPLE, "selected": []}).encode())
        self.assertEqual(status, 400)
        self.assert_nothing_written()


class Disabled(ImportCase):
    enabled = False

    def test_both_routes_are_refused_when_saving_is_off(self):
        token, csrf = self.session()
        for path in (api.PREVIEW_PATH, api.ADD_PATH):
            status, _, body = self.post(token, csrf, path, b"{}")
            self.assertEqual((status, body["error"]["code"]), (403, "saving_disabled"))
        self.assert_nothing_written()


class Preview(ImportCase):
    def test_observed_example_com_pair_is_new_and_nothing_is_written(self):
        token, csrf = self.session()
        status, _, body = self.preview(token, csrf)
        self.assertEqual(status, 200, body)
        result = body["import"]
        self.assertEqual(result["status"], "preview")
        self.assertEqual([(i["domain"], i["include_www"], i["status"]) for i in result["items"]],
                         [("example.com", True, "new")])
        self.assertEqual((result["counts"], result["revision"]), ({"new": 1, "already_present": 0, "invalid": 0}, 0))
        self.assert_nothing_written()

    def test_lab_test_tld_is_reported_invalid(self):
        token, csrf = self.session()
        status, _, body = self.preview(token, csrf, TEST_TLD)
        self.assertEqual(status, 200)
        self.assertEqual(body["import"]["items"][0]["status"], "invalid")
        self.assert_nothing_written()

    def test_invalid_inventory_is_422_without_echoing_values(self):
        token, csrf = self.session()
        bad = {**EXAMPLE, "source": {"kind": "aapanel", "label": "x", "api_key": "SECRET-VALUE-XYZ"}}
        status, _, body = self.preview(token, csrf, bad)
        self.assertEqual((status, body["error"]["code"]), (422, "invalid_inventory"))
        self.assertNotIn("SECRET-VALUE", json.dumps(body))
        self.assert_nothing_written()

    def test_unreadable_saved_config_is_503(self):
        self.config.write_text(json.dumps({"domains": [{"domain": ["a.com"]}], "revision": 1}))
        token, csrf = self.session()
        status, _, body = self.preview(token, csrf)
        self.assertEqual((status, body["error"]["code"]), (503, "config_unreadable"))


class Add(ImportCase):
    def test_selected_add_records_the_session_user_and_repeats_are_unchanged(self):
        token, csrf = self.session()
        status, _, body = self.add(token, csrf, ["example.com"])
        self.assertEqual((status, body["import"]["status"], body["import"]["revision"]), (200, "saved", 1), body)
        self.assertEqual([(d["domain"], d["include_www"]) for d in self.loaded()["domains"]], [("example.com", True)])
        intent = self.events()[0]
        self.assertEqual((intent["actor"], intent["op"], intent["domains"]),
                         ({"user": USER, "uid": None, "via": "panel"}, "import", ["example.com"]))
        status, _, body = self.add(token, csrf, ["example.com"], request_id="import-panel-0000002")
        self.assertEqual((status, body["import"]["status"]), (200, "unchanged"))
        self.assertEqual(self.loaded()["revision"], 1)
        status, _, body = self.add(token, csrf, ["example.com"])
        self.assertEqual((status, body["import"]["status"]), (200, "duplicate"))

    def test_changed_selection_with_an_unknown_name_is_not_a_replay(self):
        token, csrf = self.session()
        self.add(token, csrf, ["example.com"])
        status, _, body = self.add(token, csrf, ["example.com", "zz-unknown.com"])
        self.assertEqual((status, body["error"]["code"]), (409, "request_reused"))
        self.assertNotIn("zz-unknown", json.dumps(body))

    def test_invalid_and_unknown_selections_are_reported_and_not_echoed(self):
        token, csrf = self.session()
        status, _, body = self.add(token, csrf, ["shop-lab.com", "app.shop-lab.com", "zz-unknown.com"],
                                   inventory=COM)
        self.assertEqual(status, 200, body)
        self.assertEqual([(i["domain"], i["status"]) for i in body["import"]["items"]],
                         [("shop-lab.com", "added"), ("app.shop-lab.com", "invalid"), (None, "invalid")])
        self.assertNotIn("zz-unknown", json.dumps(body))

    def test_nothing_valid_selected_is_unchanged_and_writes_nothing(self):
        token, csrf = self.session()
        status, _, body = self.add(token, csrf, ["igr-tenant.example.test"], inventory=TEST_TLD)
        self.assertEqual((status, body["import"]["status"]), (200, "unchanged"))
        self.assertFalse(self.config.exists())

    def test_bad_selection_is_422(self):
        token, csrf = self.session()
        for selected in ([], ["a b.com"], ["x" * 300]):
            status, _, body = self.add(token, csrf, selected)
            self.assertEqual((status, body["error"]["code"]), (422, "invalid_selection"))
        self.assert_nothing_written()

    def test_concurrent_requests_add_each_domain_once(self):
        tokens = [self.session() for _ in range(3)]
        out, gate = [None] * 3, threading.Barrier(3)

        def work(i):
            gate.wait()
            out[i] = self.add(*tokens[i], ["shop-lab.com", "igr-tenant.com"], inventory=COM,
                              request_id=f"import-panel-conc-{i:04d}")
        threads = [threading.Thread(target=work, args=(i,)) for i in range(3)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(o[2]["import"]["status"] for o in out), ["saved", "unchanged", "unchanged"], out)
        self.assertEqual(sorted(d["domain"] for d in self.loaded()["domains"]), ["igr-tenant.com", "shop-lab.com"])
        self.assertEqual(self.loaded()["revision"], 1)

    def test_manual_save_and_state_still_work_after_an_import(self):
        token, csrf = self.session()
        self.add(token, csrf, ["example.com"])
        status, _, body = self.save(token, csrf, envelope("other.com", request_id="manual-panel-000000001", revision=1))
        self.assertEqual((status, body["save"]["status"]), (200, "saved"), body)
        status, _, body = self.state(token)
        self.assertEqual((body["revision"], body["domains"]), (2, ["example.com", "other.com"]))

    def test_malformed_saved_config_fails_closed(self):
        self.config.write_text(json.dumps({"domains": [{"domain": ["a.com"]}], "revision": 1}))
        before = self.config.read_bytes()
        token, csrf = self.session()
        status, _, body = self.add(token, csrf, ["example.com"])
        self.assertEqual((status, body["error"]["code"]), (503, "config_unreadable"))
        self.assertEqual(self.config.read_bytes(), before)

    def test_unexpected_exception_is_a_500_not_a_dropped_connection(self):
        from unittest.mock import patch
        token, csrf = self.session()
        with patch("domain_import.bulk_add", side_effect=RuntimeError("boom")):
            status, _, body = self.add(token, csrf, ["example.com"])
        self.assertEqual((status, body["error"]["code"]), (500, "import_failed"))
        self.assertNotIn("boom", json.dumps(body))


class UiWiring(unittest.TestCase):
    """The browser suite (test_panel_main_ui: import) has no Domains list route, so the
    entry point is checked in the sources."""

    def test_domains_list_links_to_the_import_view_and_the_route_exists(self):
        static = ROOT / "master" / "panel" / "static"
        self.assertIn("href: '#/domains/import'", (static / "domains.js").read_text())
        self.assertIn("view: 'domain_import'", (static / "panel.js").read_text())
        for name in ("domain-import.js", "domain-import-client.js"):
            self.assertIn(f"master/panel/static/{name}",
                          (ROOT / "packaging" / "manifests" / "master.files").read_text())


if __name__ == "__main__":
    unittest.main()
