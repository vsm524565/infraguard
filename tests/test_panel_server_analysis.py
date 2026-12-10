"""Panel server analysis preview route (master/panel/server_analysis_api.py through app.py).

Live loopback panel per test, temporary paths only. The analysis is the
observed lab .111 fixture (tests/fixtures/dssa_analysis_111.json).

    python3 -m unittest tests.test_panel_server_analysis -v
"""

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))
sys.path.insert(0, str(ROOT / "master" / "panel"))
sys.path.insert(0, str(ROOT / "tests"))

import app as panel_app  # noqa: E402
import server_analysis_api as api  # noqa: E402
from test_panel_auth import ORIGIN  # noqa: E402
from test_panel_domain_save import SaveCase  # noqa: E402

LAB = json.loads((ROOT / "tests" / "fixtures" / "dssa_analysis_111.json").read_text())


def body(analysis=LAB):
    return json.dumps({"analysis": analysis}).encode()


class Route(SaveCase):
    def post(self, token, csrf, raw=None, path=api.PREVIEW_PATH, origin=ORIGIN):
        return self.save(token, csrf, body=body() if raw is None else raw, origin=origin, path=path)

    def test_observed_lab_analysis_is_reviewed_without_writing(self):
        token, csrf = self.session()
        status, _, answer = self.post(token, csrf)
        self.assertEqual(status, 200, answer)
        review = answer["analysis"]["review"]
        self.assertEqual((answer["analysis"]["valid"], review["ready"], review["enrollment"]), (True, True, {"os": "ubuntu"}))
        self.assertEqual((review["web_server"]["name"], review["web_server"]["confidence"]), ("nginx", "inferred"))
        self.assertEqual((review["web_server"]["attribution"], review["web_server"]["verified"]),
                         ("inferred_from_unit_and_port", False))
        self.assert_nothing_written()

    def test_blocked_system_is_200_with_blockers_and_no_enrollment_os(self):
        token, csrf = self.session()
        doc = copy.deepcopy(LAB)
        doc.update(os={"id": "alpine"}, package_manager="apk", init_system="openrc")
        status, _, answer = self.post(token, csrf, body(doc))
        self.assertEqual(status, 200)
        review = answer["analysis"]["review"]
        self.assertEqual((review["ready"], review["enrollment"]), (False, None))
        self.assertEqual(len(review["blockers"]), 3)

    def test_invalid_document_is_422_and_values_are_not_echoed(self):
        token, csrf = self.session()
        doc = copy.deepcopy(LAB)
        doc["password"] = "SECRET-VALUE-XYZ"
        status, _, answer = self.post(token, csrf, body(doc))
        self.assertEqual((status, answer["error"]["code"]), (422, "invalid_analysis"))
        self.assertNotIn("SECRET-VALUE", json.dumps(answer))
        self.assertIsNone(answer["analysis"]["review"])

    def test_refused_before_the_body(self):
        for extra in ([], [("Origin", "https://evil.example")]):
            self.refused_without_body([("Origin", ORIGIN)], 401, path=api.PREVIEW_PATH)
        token, csrf = self.session()
        _, other = self.session()
        cookie = ("Cookie", f"{panel_app.COOKIE}={token}")
        for extra in ([cookie, (panel_app.CSRF_HEADER, csrf)],
                      [cookie, (panel_app.CSRF_HEADER, csrf), ("Origin", "https://evil.example")],
                      [cookie, (panel_app.CSRF_HEADER, csrf), ("Origin", ORIGIN), ("Sec-Fetch-Site", "cross-site")],
                      [cookie, ("Origin", ORIGIN)], [cookie, ("Origin", ORIGIN), (panel_app.CSRF_HEADER, other)]):
            with self.subTest(extra=extra):
                self.refused_without_body(extra, 403, path=api.PREVIEW_PATH)
        self.assert_nothing_written()

    def test_framing_size_path_and_method(self):
        token, csrf = self.session()
        self.assertEqual(self.post(token, csrf, b"{}", path=api.PREVIEW_PATH + "?x=1")[0], 400)
        self.assertEqual(self.post(token, csrf, b"x" * (api.MAX_BODY_BYTES + 1))[0], 413)
        status, headers, _ = self.state(token, path=api.PREVIEW_PATH)
        self.assertEqual((status, headers["allow"]), (405, ["POST"]))
        status, _, _ = self.call("POST", api.PREVIEW_PATH, body(), [
            ("Origin", ORIGIN), (panel_app.CSRF_HEADER, csrf), ("Content-Type", "text/plain")], token=token)
        self.assertEqual(status, 415)

    def test_body_shape(self):
        token, csrf = self.session()
        for raw in (b"not json", b"[]", b'{"analysis":{},"analysis":{}}', b'{"analysis":{},"actor":1}', b"{}"):
            with self.subTest(raw=raw[:30]):
                status, _, answer = self.post(token, csrf, raw)
                self.assertEqual((status, answer["error"]["code"]), (400, "invalid_request"))
        self.assert_nothing_written()

    def test_unexpected_exception_is_a_500(self):
        from unittest.mock import patch
        token, csrf = self.session()
        with patch("server_analysis.review", side_effect=RuntimeError("boom")):
            status, _, answer = self.post(token, csrf)
        self.assertEqual((status, answer["error"]["code"]), (500, "analysis_failed"))
        self.assertNotIn("boom", json.dumps(answer))


class WorksWithSavingOff(SaveCase):
    enabled = False

    def test_review_does_not_need_saving(self):
        token, csrf = self.session()
        status, _, answer = self.save(token, csrf, body=body(), path=api.PREVIEW_PATH)
        self.assertEqual((status, answer["analysis"]["review"]["ready"]), (200, True))


if __name__ == "__main__":
    unittest.main()
