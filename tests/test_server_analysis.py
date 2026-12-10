"""Server analysis adapter and classifier (master/server_analysis.py). Pure, offline.

Fixtures: tests/fixtures/dssa_analysis_111.json is the observed lab .111
analysis (ownership inferred or unknown, as DSSA reports none).

    python3 -m unittest tests.test_server_analysis -v
"""

import copy
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))

import server_analysis as sa  # noqa: E402

LAB = json.loads((ROOT / "tests" / "fixtures" / "dssa_analysis_111.json").read_text())


def variant(**changes):
    doc = copy.deepcopy(LAB)
    for key, value in changes.items():
        doc[key] = value
    return doc


def codes(result, kind):
    return [c["code"] for c in result["review"][kind]]


def owned(port, unit="nginx.service", exe="/www/server/nginx/sbin/nginx", confidence="confirmed", bind="0.0.0.0"):
    owner = {"kind": "systemd_unit", "unit": unit, "confidence": confidence}
    if exe is not None:
        owner["exe"] = exe
    return {"port": port, "bind": bind, "owner": owner}


def with_listeners(*listeners, drop=(80, 888)):
    doc = copy.deepcopy(LAB)
    doc["listeners"] = [li for li in doc["listeners"] if li["port"] not in drop] + list(listeners)
    return doc


class ObservedLabTests(unittest.TestCase):
    def test_fixture_has_no_fabricated_per_port_ownership(self):
        self.assertFalse(any("owner" in li for li in LAB["listeners"]))

    def test_lab_111_is_ready_with_the_sole_active_candidate_inferred_and_unverified(self):
        result = sa.review(LAB)
        self.assertTrue(result["valid"], result)
        review = result["review"]
        self.assertEqual((review["ready"], review["blockers"]), (True, []))
        self.assertEqual(review["enrollment"], {"os": "ubuntu"})
        server = review["web_server"]
        self.assertEqual((server["name"], server["unit"], server["exe"], server["confidence"], server["ports"]),
                         ("nginx", "nginx.service", "/www/server/nginx/sbin/nginx", "inferred", [80]))
        self.assertEqual((server["attribution"], server["verified"]), ("inferred_from_unit_and_port", False))
        self.assertEqual(codes(result, "warnings"), ["release_not_exercised", "ownership_unverified"])

    def test_listener_rows_never_claim_an_owner(self):
        rows = {r["port"]: r for r in sa.review(LAB)["review"]["listeners"]}
        for row in rows.values():
            self.assertEqual((row["owner"], row["confidence"], row["verified"]), (None, "unknown", False))
        self.assertEqual(rows[80]["role"], "web")
        for port in (22, 53, 888, 18443, 19443, 28760):
            self.assertEqual(rows[port]["role"], "other")

    def test_no_port_80_443_listener_means_unknown_not_inferred(self):
        doc = with_listeners(drop=(80, 888))
        review = sa.review(doc)["review"]
        self.assertEqual((review["web_server"]["confidence"], review["web_server"]["ports"]), ("unknown", []))
        self.assertIn("web_server_ownership_unknown", [w["code"] for w in review["warnings"]])

    def test_source_never_gets_a_verified_flag_anywhere(self):
        for doc in (LAB, with_listeners(owned(80))):
            review = sa.review(doc)["review"]
            self.assertIs(review["web_server"]["verified"], False)
            self.assertTrue(all(r["verified"] is False for r in review["listeners"]))
            self.assertNotIn('"confirmed"', json.dumps(review))


class OwnershipClaimTests(unittest.TestCase):
    def review(self, doc):
        return sa.review(doc)["review"]

    def warn(self, review):
        return [w["code"] for w in review["warnings"]]

    def test_a_consistent_claim_is_only_reported_confirmed(self):
        review = self.review(with_listeners(owned(80)))
        server = review["web_server"]
        self.assertEqual((server["confidence"], server["attribution"], server["verified"], server["ports"]),
                         ("reported_confirmed", "reported_by_source", False, [80]))
        self.assertIn("ownership_unverified", self.warn(review))
        self.assertEqual({r["confidence"] for r in review["listeners"] if r["port"] == 80}, {"reported_confirmed"})

    def test_matching_unit_but_different_executable_is_demoted(self):
        review = self.review(with_listeners(owned(80, exe="/usr/sbin/nginx")))
        self.assertEqual(review["web_server"]["confidence"], "inferred")
        self.assertEqual(review["web_server"]["attribution"], "inferred_from_unit_and_port")
        self.assertTrue({"owner_executable_mismatch", "confirmed_claim_demoted"} <= set(self.warn(review)))

    def test_claim_without_an_executable_cannot_be_checked_and_is_demoted(self):
        review = self.review(with_listeners(owned(80, exe=None)))
        self.assertEqual(review["web_server"]["confidence"], "inferred")
        self.assertTrue({"owner_executable_unverifiable", "confirmed_claim_demoted"} <= set(self.warn(review)))

    def test_claim_with_no_service_executable_is_demoted(self):
        doc = with_listeners(owned(80))
        del doc["web_servers"][0]["exec_path"]
        review = self.review(doc)
        self.assertEqual(review["web_server"]["confidence"], "inferred")

    def test_another_active_web_server_is_a_competing_owner(self):
        doc = with_listeners(owned(80))
        doc["web_servers"].append({"name": "apache", "service_state": "active", "service_name": "apache2.service"})
        review = self.review(doc)
        self.assertEqual(review["web_server"]["name"], "nginx")
        self.assertEqual(review["web_server"]["confidence"], "inferred")
        self.assertTrue({"competing_web_server", "confirmed_claim_demoted", "multiple_web_servers"} <= set(self.warn(review)))

    def test_a_second_listener_on_the_claimed_port_with_another_executable_demotes(self):
        doc = with_listeners(owned(80), owned(80, exe="/usr/sbin/other", bind="::"))
        review = self.review(doc)
        self.assertEqual(review["web_server"]["confidence"], "inferred")
        self.assertIn("competing_listener_owner", self.warn(review))

    def test_port_attributed_to_another_unit_is_unknown_not_claimed(self):
        doc = with_listeners(owned(80, unit="haproxy.service", exe="/usr/sbin/haproxy"))
        review = self.review(doc)
        self.assertEqual((review["web_server"]["confidence"], review["web_server"]["ports"]), ("unknown", []))
        self.assertIn("web_port_other_owner", self.warn(review))
        doc = with_listeners(owned(80), owned(443, unit="haproxy.service", exe="/usr/sbin/haproxy"))
        self.assertEqual(self.review(doc)["web_server"]["confidence"], "unknown")

    def test_inferred_claim_is_not_promoted(self):
        review = self.review(with_listeners(owned(80, confidence="inferred")))
        self.assertEqual(review["web_server"]["confidence"], "inferred")
        self.assertNotIn("confirmed_claim_demoted", self.warn(review))

    def test_contradictory_owners_between_two_servers_are_ambiguous_not_picked(self):
        doc = with_listeners(owned(80, exe="/usr/sbin/nginx"))
        doc["web_servers"].append({"name": "apache", "service_state": "active", "service_name": "apache2.service",
                                   "exec_path": "/usr/sbin/apache2"})
        doc["listeners"].append(owned(443, unit="apache2.service", exe="/usr/sbin/apache2"))
        review = self.review(doc)
        self.assertIsNone(review["web_server"])
        self.assertIn("web_server_ambiguous", self.warn(review))


class BlockerTests(unittest.TestCase):
    def test_unsupported_os_is_a_blocker_without_an_enrollment_os(self):
        for os_id in ("alpine", "centos", "rocky"):
            with self.subTest(os_id=os_id):
                result = sa.review(variant(os={"id": os_id, "version_id": "1"}))
                self.assertEqual((result["review"]["ready"], result["review"]["enrollment"]), (False, None))
                self.assertIn("unsupported_os", codes(result, "blockers"))

    def test_supported_families_match_onboarding_and_installer(self):
        import onboarding_os
        self.assertEqual(set(sa.FAMILY_MANAGERS), set(onboarding_os.OS_FAMILIES))
        for family, managers in (("ubuntu", "apt-get"), ("debian", "apt-get"), ("almalinux", "dnf")):
            result = sa.review(variant(os={"id": family, "version_id": "1"}, package_manager=managers))
            self.assertTrue(result["review"]["ready"], family)
            self.assertEqual(result["review"]["enrollment"], {"os": family})
        text = (ROOT / "installer" / "install.sh").read_text()
        for manager in sa.PACKAGE_MANAGERS:
            self.assertIn(f'PACKAGE_MANAGER="{manager}"', text)

    def test_unsupported_package_manager_is_a_blocker(self):
        for manager in ("zypper", "apk", "pacman"):
            result = sa.review(variant(package_manager=manager))
            self.assertIn("unsupported_package_manager", codes(result, "blockers"))
            self.assertFalse(result["review"]["ready"])

    def test_missing_systemd_is_a_blocker(self):
        for init in ("sysvinit", "openrc", "unknown"):
            result = sa.review(variant(init_system=init))
            self.assertIn("systemd_missing", codes(result, "blockers"))

    def test_blockers_do_not_depend_on_ownership_and_stack(self):
        result = sa.review(variant(os={"id": "alpine"}, package_manager="apk", init_system="openrc"))
        self.assertEqual(sorted(codes(result, "blockers")),
                         ["systemd_missing", "unsupported_os", "unsupported_package_manager"])

    def test_mismatched_manager_is_only_a_warning(self):
        result = sa.review(variant(package_manager="dnf"))
        self.assertTrue(result["review"]["ready"])
        self.assertIn("package_manager_mismatch", codes(result, "warnings"))

    def test_an_exercised_release_has_no_release_note(self):
        result = sa.review(variant(os={"id": "ubuntu", "version_id": "26.04"}))
        self.assertNotIn("release_not_exercised", codes(result, "warnings"))


class WebServerTests(unittest.TestCase):
    def test_two_active_servers_are_ambiguous_not_guessed(self):
        doc = copy.deepcopy(LAB)
        doc["web_servers"].append({"name": "apache", "service_state": "active", "service_name": "apache2.service"})
        review = sa.review(doc)["review"]
        self.assertIsNone(review["web_server"])
        self.assertEqual({w["code"] for w in review["warnings"]} & {"multiple_web_servers", "web_server_ambiguous"},
                         {"multiple_web_servers", "web_server_ambiguous"})

    def test_attribution_picks_between_two_active_servers(self):
        doc = with_listeners(owned(80, confidence="inferred"))
        doc["web_servers"].append({"name": "apache", "service_state": "active", "service_name": "apache2.service"})
        review = sa.review(doc)["review"]
        self.assertEqual(review["web_server"]["name"], "nginx")
        self.assertIn("multiple_web_servers", [w["code"] for w in review["warnings"]])

    def test_stopped_distro_unit_is_not_the_active_server(self):
        doc = copy.deepcopy(LAB)
        doc["web_servers"][0]["service_state"] = "inactive"
        doc["web_servers"].append({"name": "apache", "service_state": "active", "service_name": "apache2.service"})
        review = sa.review(doc)["review"]
        self.assertEqual(review["web_server"]["name"], "apache")
        self.assertEqual(review["web_server"]["confidence"], "inferred")

    def test_no_active_server_and_no_web_listener_warn(self):
        doc = copy.deepcopy(LAB)
        for server in doc["web_servers"]:
            server["service_state"] = "inactive"
        doc["listeners"] = [li for li in doc["listeners"] if li["port"] not in (80, 443)]
        review = sa.review(doc)["review"]
        self.assertIsNone(review["web_server"])
        self.assertTrue({"no_active_web_server", "no_web_listener"} <= {w["code"] for w in review["warnings"]})
        self.assertTrue(review["ready"], "a missing web server does not block the Agent")

    def test_port_attributed_to_another_unit_warns(self):
        doc = copy.deepcopy(LAB)
        doc["listeners"].append({"port": 443, "bind": "0.0.0.0", "owner": {"kind": "systemd_unit", "unit": "haproxy.service", "confidence": "inferred"}})
        self.assertIn("web_port_other_owner", [w["code"] for w in sa.review(doc)["review"]["warnings"]])


class ValidationTests(unittest.TestCase):
    def test_unknown_fields_are_refused_by_name_only(self):
        doc = copy.deepcopy(LAB)
        doc["password"] = "SECRET-VALUE-XYZ"
        doc["source"]["token"] = "SECRET-VALUE-XYZ"
        doc["listeners"][0]["pid"] = 1
        doc["web_servers"][0]["cmdline"] = "SECRET-VALUE-XYZ"
        result = sa.review(doc)
        self.assertFalse(result["valid"])
        text = json.dumps(result)
        for name in ("password", "source.token", "listeners[0].pid", "web_servers[0].cmdline"):
            self.assertIn(f"{name}: unknown field", text)
        self.assertNotIn("SECRET-VALUE", text)
        self.assertIsNone(result["review"])

    def test_shape_and_bounds(self):
        bad_docs = [None, [], {}, variant(schema_version=True), variant(schema="x"),
                    variant(source={"kind": "plesk", "label": "x"}), variant(os="ubuntu"),
                    variant(web_servers=[{"name": "caddy", "service_state": "active"}]),
                    variant(web_servers=[{"name": "nginx", "service_state": "weird"}]),
                    variant(web_servers=[{"name": "nginx", "service_state": "active", "path": "relative"}]),
                    variant(web_servers=[{"name": "nginx", "service_state": "active", "service_name": "x;rm"}] ),
                    variant(listeners=[{"port": 0, "bind": "0.0.0.0"}]),
                    variant(listeners=[{"port": True, "bind": "0.0.0.0"}]),
                    variant(listeners=[{"port": 80, "bind": "a b"}]),
                    variant(listeners=[{"port": 80, "bind": "0.0.0.0", "owner": {"kind": "x", "confidence": "inferred"}}]),
                    variant(listeners=[{"port": 80, "bind": "0.0.0.0", "owner": {"kind": "process", "confidence": "sure"}}]),
                    variant(listeners=[{"port": 80, "bind": "0.0.0.0"}] * (sa.MAX_LISTENERS + 1)),
                    variant(web_servers=[{"name": "nginx", "service_state": "active"}] * (sa.MAX_WEB_SERVERS + 1)),
                    variant(panels=["x"] * (sa.MAX_PANELS + 1)), variant(panels="aapanel"),
                    variant(package_manager="Apt Get"), variant(init_system=None)]
        for doc in bad_docs:
            with self.subTest(doc=str(doc)[:50]):
                result = sa.review(doc)
                self.assertFalse(result["valid"])
                self.assertIsNone(result["review"])
                self.assertLessEqual(len(result["problems"]), 30)

    def test_non_ascii_and_oversized_strings_are_refused(self):
        doc = variant(source={"kind": "dssa", "label": "café"})
        self.assertFalse(sa.review(doc)["valid"])
        doc = variant(web_servers=[{"name": "nginx", "service_state": "active", "version": "x" * 200}])
        self.assertFalse(sa.review(doc)["valid"])

    def test_pure_no_io_no_network(self):
        with patch("builtins.open", side_effect=AssertionError("file")), \
                patch("socket.socket", side_effect=AssertionError("network")), \
                patch("subprocess.Popen", side_effect=AssertionError("process")):
            self.assertTrue(sa.review(LAB)["valid"])

    def test_no_same_host_matching(self):
        self.assertNotIn("hostname", json.dumps(sa.review(LAB)))
        self.assertNotIn("machine", json.dumps(sa.review(LAB)).lower())
        self.assertNotIn("registry", (ROOT / "master" / "server_analysis.py").read_text().lower())


if __name__ == "__main__":
    unittest.main()
