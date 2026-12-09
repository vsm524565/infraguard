"""Inventory import: preview, select, bulk add (master/domain_import.py).

Offline. Real domain-monitor/domain-dispatch.sh, temporary state only, no
network. Sample inventories: tests/fixtures/aapanel_inventory_111*.json
(the lab site as observed, and a .com mirror, since only .com is accepted).

    python3 -m unittest tests.test_domain_import -v
"""

import copy
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))

import domain_import as imp  # noqa: E402
import domain_setup_save as saver  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
LAB = json.loads((FIX / "aapanel_inventory_111.json").read_text())
EXAMPLE = json.loads((FIX / "aapanel_inventory_111_example.json").read_text())
COM = json.loads((FIX / "aapanel_inventory_111_com.json").read_text())
ACTOR = {"user": "alice", "uid": 1001, "via": "operator-api"}
NOW = 1796000000


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "etc").mkdir()
        (root / "state").mkdir()
        self.config, self.state = root / "etc" / "domains.json", root / "state"
        patcher = patch.object(saver, "log_error")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.n = 0

    def rid(self):
        self.n += 1
        return f"import-request-{self.n:08d}"

    def add(self, selected, inventory=COM, request_id=None, actor=ACTOR):
        return imp.bulk_add(inventory, selected, config_path=self.config, state_dir=self.state,
                            actor=actor, request_id=request_id or self.rid(), now=NOW)

    def preview(self, inventory=COM):
        return imp.preview(inventory, config_path=self.config)

    def loaded(self):
        return json.loads(self.config.read_text())

    def events(self):
        path = self.state / saver.JOURNAL_FILE
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


class AdapterTests(Case):
    def test_lab_site_as_observed_is_invalid_not_added(self):
        result = self.preview(LAB)
        self.assertEqual([(i["domain"], i["include_www"], i["status"]) for i in result["items"]],
                         [("igr-tenant.example.test", True, "invalid")])
        self.assertIn(".com", result["items"][0]["errors"][0])
        self.assertEqual(self.add(["igr-tenant.example.test"], LAB)["status"], "unchanged")
        self.assertFalse(self.config.exists())

    def test_lab_example_com_pair_is_accepted_and_added_once(self):
        """Actual lab .111 aaPanel bindings: apex example.com + www alias. Never resolved or probed here."""
        pv = self.preview(EXAMPLE)
        self.assertEqual([(i["domain"], i["include_www"], i["status"]) for i in pv["items"]],
                         [("example.com", True, "new")])
        result = self.add(["example.com"], EXAMPLE)
        self.assertEqual((result["status"], result["revision"]), ("saved", 1), result)
        self.assertEqual([(d["domain"], d["include_www"]) for d in self.loaded()["domains"]],
                         [("example.com", True)])
        again = self.add(["example.com"], EXAMPLE)
        self.assertEqual(again["status"], "unchanged")
        self.assertEqual(self.preview(EXAMPLE)["items"][0]["status"], "already_present")

    def test_igr_aapanel_subdomain_pair_is_rejected_under_the_single_label_rule(self):
        inv = {**EXAMPLE, "sites": [{"name": "igr-aapanel.example.com",
                                     "aliases": ["www.igr-aapanel.example.com"]}]}
        item = self.preview(inv)["items"][0]
        self.assertEqual((item["domain"], item["include_www"], item["status"]),
                         ("igr-aapanel.example.com", True, "invalid"))

    def test_com_mirror_folds_www_and_dedupes_and_reports_invalid(self):
        result = self.preview()
        rows = {i["domain"]: i for i in result["items"]}
        self.assertEqual(list(rows), ["igr-tenant.com", "shop-lab.com",
                                      "app.shop-lab.com"])
        self.assertEqual((rows["igr-tenant.com"]["include_www"], rows["igr-tenant.com"]["status"]),
                         (True, "new"))
        self.assertEqual((rows["shop-lab.com"]["include_www"], rows["shop-lab.com"]["status"]),
                         (False, "new"))
        self.assertEqual(rows["app.shop-lab.com"]["status"], "invalid")
        self.assertEqual(result["ignored_hostnames"], 1, "the wildcard")
        self.assertEqual(result["counts"], {"new": 2, "already_present": 0, "invalid": 1})

    def test_preview_is_read_only_and_does_not_spawn_anything(self):
        with patch("domain_setup._run", side_effect=AssertionError("dispatcher")), \
                patch("socket.socket", side_effect=AssertionError("network")), \
                patch("subprocess.Popen", side_effect=AssertionError("process")):
            self.assertEqual(self.preview()["status"], "preview")
        self.assertEqual(list(self.state.iterdir()), [])
        self.assertFalse(self.config.exists())

    def test_unknown_fields_are_refused_by_name_only(self):
        bad = copy.deepcopy(COM)
        bad["source"]["api_key"] = "SECRET-VALUE-XYZ"
        bad["sites"][0]["password"] = "SECRET-VALUE-XYZ"
        result = self.preview(bad)
        self.assertEqual(result["code"], "invalid_inventory")
        text = json.dumps(result)
        self.assertIn("source.api_key: unknown field", text)
        self.assertIn("sites[0].password: unknown field", text)
        self.assertNotIn("SECRET-VALUE", text)

    def test_shape_limits(self):
        for bad in (None, [], {}, {**COM, "schema_version": True}, {**COM, "sites": []},
                    {**COM, "sites": [{"name": "a.com"}] * (imp.MAX_SITES + 1)},
                    {**COM, "source": {"kind": "plesk", "label": "x"}},
                    {**COM, "sites": [{"name": "a.com", "aliases": ["b.com"] * 21}]}):
            with self.subTest(bad=str(bad)[:40]):
                self.assertEqual(self.preview(bad)["status"], "invalid")

    def test_non_plain_host_text_is_ignored_not_echoed(self):
        inv = {**COM, "sites": [{"name": "ok.com", "aliases": ["bé.com", "a b.com", 5, "../x"]}]}
        result = self.preview(inv)
        self.assertEqual([i["domain"] for i in result["items"] if i["status"] == "new"], ["ok.com"])
        self.assertEqual(result["ignored_hostnames"], 4)


class BulkAddTests(Case):
    def test_adds_selected_with_default_checks_in_one_revision(self):
        result = self.add(["igr-tenant.com", "shop-lab.com"])
        self.assertEqual((result["status"], result["revision"], result["audit"]), ("saved", 1, "recorded"), result)
        config = self.loaded()
        self.assertEqual([(d["domain"], d["include_www"]) for d in config["domains"]],
                         [("igr-tenant.com", True), ("shop-lab.com", False)])
        self.assertEqual((config["revision"], config["timezone"]), (1, "UTC"))
        self.assertEqual(config["domains"][0]["checks"]["https"]["schedule"], "* * * * *")
        intent, committed = self.events()
        self.assertEqual((intent["op"], committed["event"]), ("import", "committed"))
        self.assertEqual(intent["domains"], ["igr-tenant.com", "shop-lab.com"])
        self.assertEqual(intent["actor"], ACTOR)
        self.assertEqual({r["domain"]: r["status"] for r in result["items"]},
                         {"igr-tenant.com": "added", "shop-lab.com": "added"})

    def test_only_selected_items_are_added(self):
        self.add(["shop-lab.com"])
        self.assertEqual([d["domain"] for d in self.loaded()["domains"]], ["shop-lab.com"])

    def test_invalid_and_unknown_selection_is_reported_not_added(self):
        result = self.add(["shop-lab.com", "app.shop-lab.com", "nothere.com", "shop-lab.com"])
        self.assertEqual([(r["domain"], r["status"]) for r in result["items"]],
                         [("shop-lab.com", "added"), ("app.shop-lab.com", "invalid"),
                          (None, "invalid")])
        self.assertEqual([d["domain"] for d in self.loaded()["domains"]], ["shop-lab.com"])

    def test_bad_requests_touch_nothing(self):
        for selected in ([], None, "shop-lab.com", [1], ["a.com"] * 0, ["x%d.com" % i for i in range(101)]):
            with self.subTest(selected=str(selected)[:20]):
                self.assertEqual(self.add(selected)["code"], "invalid_selection")
        self.assertEqual(self.add(["shop-lab.com"], request_id="short")["code"], "invalid_request")
        self.assertEqual(self.add(["shop-lab.com"], inventory={})["code"], "invalid_inventory")
        self.assertEqual(list(self.state.iterdir()), [])
        self.assertFalse(self.config.exists())


class ReviewFixTests(Case):
    def test_adding_an_unknown_or_invalid_name_changes_the_request(self):
        rid = "import-request-00000050"
        self.assertEqual(self.add(["shop-lab.com"], request_id=rid)["status"], "saved")
        self.assertEqual(self.add(["shop-lab.com"], request_id=rid)["status"], "duplicate")
        for extra in ("nothere.com", "app.shop-lab.com"):
            with self.subTest(extra=extra):
                again = self.add(["shop-lab.com", extra], request_id=rid)
                self.assertEqual((again["status"], again["code"]), ("conflict", "request_reused"), again)
        self.assertEqual(len(self.loaded()["domains"]), 1)

    def test_order_and_exact_selection_are_part_of_the_request(self):
        rid = "import-request-00000051"
        self.add(["shop-lab.com", "igr-tenant.com"], request_id=rid)
        self.assertEqual(self.add(["shop-lab.com", "igr-tenant.com"], request_id=rid)["status"], "duplicate")
        self.assertEqual(self.add(["igr-tenant.com", "shop-lab.com"], request_id=rid)["code"], "request_reused")
        self.assertEqual(self.add(["shop-lab.com"], request_id=rid)["code"], "request_reused")

    def test_the_duplicate_survives_later_state_changes(self):
        rid = "import-request-00000052"
        self.add(["shop-lab.com", "nothere.com"], request_id=rid)
        saver.save({"domain": "other.com"}, config_path=self.config, state_dir=self.state, actor=ACTOR,
                   request_id="manual-request-0000003", expected_revision=1, now=NOW)
        self.assertEqual(self.add(["shop-lab.com", "nothere.com"], request_id=rid)["status"], "duplicate")

    def test_unknown_selection_is_not_echoed(self):
        result = self.add(["shop-lab.com", "zz-secret-looking-name.com"])
        self.assertNotIn("zz-secret", json.dumps(result))
        self.assertEqual([r["domain"] for r in result["items"]], ["shop-lab.com", None])
        self.assertNotIn("zz-secret", (self.state / saver.JOURNAL_FILE).read_text())

    def test_selected_strings_are_bounded_and_plain(self):
        for bad in ("x" * 254 + ".com", "a b.com", "A.COM", "../x", "a\u00e9.com", ""):
            with self.subTest(bad=bad[:20]):
                self.assertEqual(self.add([bad])["code"], "invalid_selection")
        self.assertEqual(list(self.state.iterdir()), [])

    def test_malformed_saved_entries_fail_closed_without_a_traceback(self):
        base = {"schema": "infraguard.domain-config", "schema_version": 1, "timezone": "UTC", "revision": 3}
        for entry in ({"domain": ["a.com"]}, {"domain": {"x": 1}}, {"domain": None}, {"domain": 5},
                      {"checks": {}}, "shop-lab.com", None, []):
            with self.subTest(entry=str(entry)):
                self.config.write_text(json.dumps({**base, "domains": [entry]}))
                before = self.config.read_bytes()
                self.assertEqual(self.preview()["code"], "config_unreadable")
                self.assertEqual(self.add(["shop-lab.com"])["code"], "config_unreadable")
                self.assertEqual(self.config.read_bytes(), before)
        self.assertFalse([e for e in self.events() if e["event"] == "intent"])


class RepeatAndPreserveTests(Case):
    def seed(self):
        self.config.write_text(json.dumps({
            "schema": "infraguard.domain-config", "schema_version": 1, "timezone": "Europe/London",
            "revision": 7, "probe_label": "local",
            "domains": [{"domain": "shop-lab.com", "include_www": False,
                         "checks": {"https": {"enabled": True, "schedule": "*/5 * * * *"},
                                    "dns": {"enabled": False, "schedule": "0 3 * * *"}}}]},
            indent=2) + "\n")

    def test_existing_domain_keeps_schedules_zone_and_metadata(self):
        self.seed()
        before = self.loaded()
        pv = self.preview()
        self.assertEqual({i["domain"]: i["status"] for i in pv["items"]},
                         {"igr-tenant.com": "new", "shop-lab.com": "already_present",
                          "app.shop-lab.com": "invalid"})
        self.assertEqual(pv["revision"], 7)
        result = self.add(["shop-lab.com", "igr-tenant.com"])
        self.assertEqual((result["status"], result["revision"]), ("saved", 8), result)
        after = self.loaded()
        self.assertEqual(after["domains"][0], before["domains"][0])
        self.assertEqual((after["timezone"], after["probe_label"]), ("Europe/London", "local"))
        self.assertEqual([r["status"] for r in result["items"]], ["already_present", "added"])
        self.assertEqual([d["domain"] for d in after["domains"]], ["shop-lab.com", "igr-tenant.com"])

    def test_repeat_import_writes_nothing(self):
        first = self.add(["igr-tenant.com", "shop-lab.com"])
        bytes_before, events = self.config.read_bytes(), self.events()
        again = self.add(["igr-tenant.com", "shop-lab.com"])
        self.assertEqual((again["status"], again["saved"], again["revision"]), ("unchanged", False, 1))
        self.assertEqual(self.config.read_bytes(), bytes_before)
        self.assertEqual(self.events(), events, "no intent for a no-op")
        self.assertEqual(first["revision"], 1)

    def test_same_request_id_is_a_duplicate_and_a_different_one_is_refused(self):
        sel = ["shop-lab.com"]
        self.assertEqual(self.add(sel, request_id="import-request-00000099")["status"], "saved")
        again = self.add(sel, request_id="import-request-00000099")
        self.assertEqual((again["status"], again["saved"], again["revision"]), ("duplicate", True, 1))
        other = self.add(["igr-tenant.com"], request_id="import-request-00000099")
        self.assertEqual(other["code"], "request_reused")
        self.assertEqual(len(self.loaded()["domains"]), 1)

    def test_a_different_actor_cannot_replay_a_request(self):
        self.add(["shop-lab.com"], request_id="import-request-00000098")
        other = self.add(["shop-lab.com"], request_id="import-request-00000098",
                         actor={"user": "bob", "uid": 1002, "via": "panel"})
        self.assertEqual(other["code"], "request_reused")

    def test_manual_create_and_update_still_work_after_an_import(self):
        self.add(["shop-lab.com"])
        r = saver.save({"domain": "other.com"}, config_path=self.config, state_dir=self.state,
                       actor=ACTOR, request_id="manual-request-0000001", expected_revision=1, now=NOW)
        self.assertEqual((r["status"], r["revision"]), ("saved", 2), r)
        dup = saver.save({"domain": "shop-lab.com"}, config_path=self.config, state_dir=self.state,
                         actor=ACTOR, request_id="manual-request-0000002", expected_revision=2, now=NOW)
        self.assertEqual(dup["code"], "domain_exists")

    def test_unreadable_config_is_refused_untouched(self):
        self.config.write_text("{not json")
        before = self.config.read_bytes()
        self.assertEqual(self.add(["shop-lab.com"])["code"], "config_unreadable")
        self.assertEqual(self.preview()["code"], "config_unreadable")
        self.assertEqual(self.config.read_bytes(), before)


class ConcurrencyTests(Case):
    def run_threads(self, jobs):
        out, gate = [None] * len(jobs), threading.Barrier(len(jobs))

        def work(i, job):
            gate.wait()
            out[i] = job()
        threads = [threading.Thread(target=work, args=(i, j)) for i, j in enumerate(jobs)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        return out

    def test_concurrent_imports_with_overlapping_selections_add_each_once(self):
        a = ["igr-tenant.com", "shop-lab.com"]
        b = ["shop-lab.com", "igr-tenant.com"]
        out = self.run_threads([lambda: self.add(a), lambda: self.add(b), lambda: self.add(a)])
        self.assertEqual(sorted(r["status"] for r in out), ["saved", "unchanged", "unchanged"], out)
        config = self.loaded()
        names = [d["domain"] for d in config["domains"]]
        self.assertEqual(sorted(names), ["igr-tenant.com", "shop-lab.com"])
        self.assertEqual(config["revision"], 1)
        self.assertEqual([e["event"] for e in self.events()], ["intent", "committed"])

    def test_concurrent_import_and_manual_create_of_the_same_domain(self):
        manual = lambda: saver.save({"domain": "shop-lab.com"}, config_path=self.config,
                                    state_dir=self.state, actor=ACTOR,
                                    request_id="manual-request-0000009", expected_revision=0, now=NOW)
        out = self.run_threads([lambda: self.add(["shop-lab.com"]), manual])
        names = [d["domain"] for d in self.loaded()["domains"]]
        self.assertEqual(names, ["shop-lab.com"], out)
        self.assertEqual(sorted(r["status"] for r in out).count("saved"), 1, out)

    def test_concurrent_disjoint_imports_both_land_with_consecutive_revisions(self):
        out = self.run_threads([lambda: self.add(["igr-tenant.com"]),
                                lambda: self.add(["shop-lab.com"])])
        self.assertEqual(sorted(r["revision"] for r in out), [1, 2], out)
        self.assertEqual(len(self.loaded()["domains"]), 2)
        self.assertEqual(self.loaded()["revision"], 2)


class CrashTests(Case):
    def test_a_crash_after_replace_is_completed_by_the_next_operation(self):
        class Crash(BaseException):
            pass
        calls = {"n": 0}
        real = saver._append

        def flaky(fd, record):
            calls["n"] += 1
            if record["event"] == "committed" and calls["n"] == 2:
                raise Crash()
            return real(fd, record)
        with patch.object(saver, "_append", flaky):
            with self.assertRaises(Crash):
                self.add(["shop-lab.com"])
        self.assertEqual(self.events()[-1]["event"], "intent")
        result = self.add(["igr-tenant.com"])
        self.assertEqual((result["status"], result["revision"]), ("saved", 2), result)
        events = self.events()
        self.assertEqual([e["event"] for e in events], ["intent", "committed", "intent", "committed"])
        self.assertTrue(events[1]["recovered"])
        self.assertEqual(len(self.loaded()["domains"]), 2)


if __name__ == "__main__":
    unittest.main()
