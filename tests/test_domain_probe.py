"""Domain probe (domain-monitor/domain-probe.sh) against local fixtures.

Every fixture scenario runs the Bash probe and the Python reference
(domain-monitor/watch.py) against the same local DNS answers, web servers,
certificates and RDAP response, inside a private network namespace
(tests/domain_probe_sandbox.py). Nothing reaches the real network.

Checks per scenario: the probe exits 0, its document passes the contract
validator, named rows have the expected outcome, and every row matches
watch.py except the differences the contract lists as intended.

Dispatcher scenarios run domain-dispatch.sh with the real probe; the
saved_* ones on a file written by the real save backend
(docs/architecture/panel-real-probe-verification.md).

    python3 -m unittest tests.test_domain_probe -v
"""

import copy
import datetime as dt
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "domain-monitor"))
sys.path.insert(0, str(ROOT / "master"))

import domain_contract as observation_contract  # noqa: E402
import domain_setup  # noqa: E402
import domain_setup_save  # noqa: E402
import parity  # noqa: E402

PROBE = ROOT / "domain-monitor" / "domain-probe.sh"
SANDBOX = ROOT / "tests" / "domain_probe_sandbox.py"
DOMAIN = "vivekshyamm.com"
WWW = f"www.{DOMAIN}"
LOCAL = "127.0.0.1"
MARKER = ["--marker", "Vivek Shyam"]
REDIRECT_ARGS = ["--require-http-redirect", "--require-www-redirect"]
CANONICAL = f"https://{DOMAIN}/"


def rdap(days=None, raw=None, status=200):
    if raw is not None:
        return {"status": status, "raw": raw}
    events = [{"eventAction": "registration", "eventDate": "2019-10-26T08:31:31Z"}]
    if days is not None:
        # Half a day off the boundary so both programs compute the same days.
        when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days, hours=12)
        events.append({"eventAction": "expiration",
                       "eventDate": when.strftime("%Y-%m-%dT%H:%M:%SZ")})
    return {"status": status, "json": {"objectClassName": "domain", "ldhName": "VIVEKSHYAMM.COM",
                                       "status": ["client transfer prohibited"],
                                       "events": events}}


BASE_ZONE = {
    DOMAIN: {"A": {"answers": [LOCAL]},
             "NS": {"answers": ["ns1.vivekshyamm.com.", "ns2.vivekshyamm.com."]},
             "MX": {"answers": ["10 mail.vivekshyamm.com."]},
             "TXT": {"answers": ['"v=spf1 +mx +a +ip4:127.0.0.1 -all"']}},
    WWW: {"A": {"answers": [LOCAL]}},
    f"_dmarc.{DOMAIN}": {"TXT": {"answers": [
        '"v=DMARC1;p=quarantine;rua=mailto:admin@vivekshyamm.com"']}},
}


def zone(**changes):
    """BASE_ZONE with name -> {type: answer} replaced per type."""
    result = copy.deepcopy(BASE_ZONE)
    for name, records in changes.items():
        result.setdefault(name, {}).update(records)
    return result


NXDOMAIN = {"status": "NXDOMAIN", "answers": []}

# Saved-configuration scenarios: the file is written by the real save
# backend (master/domain_setup_save.py, which the panel's Save calls) and
# the dispatcher reads it in place. Design: panel-real-probe-verification.md.
CHECKS = domain_setup.CHECKS
SAVE_ACTOR = {"user": "admin", "uid": None, "via": "panel"}
SAVE_NOW = int(dt.datetime(2026, 11, 25, 8, 59, tzinfo=dt.timezone.utc).timestamp())
SEED_DOMAIN = "infraguard-seed.com"
# An earlier saved file: the save must keep this domain and bump revision 41.
# Only dns and https run for it; its names do not resolve, so it makes no
# connections.
SEED_CONFIG = {
    "schema": "infraguard.domain-config", "schema_version": 1, "revision": 41,
    "timezone": "UTC",
    "domains": [{"domain": SEED_DOMAIN, "include_www": False,
                 "checks": {c: {"enabled": False}
                            for c in ("tls", "http", "mail_dns", "registration")}}]}
# The draft tests/test_panel_domain_lifecycle.py saves (SAVE_BODY there).
LIFECYCLE_DRAFT = {"domain": DOMAIN, "notifications": {"channel": "none"},
                   "checks": {"http": {"enabled": False}, "mail_dns": {"enabled": False}}}


def minute(hh_mm, day=25):
    return f"2026-11-{day}T{hh_mm}:00Z"

# name -> scenario. "expect" maps (check, endpoint, target) -> outcome.
SCENARIOS = {
    "pilot": {
        "doc": "Recorded pilot: apex up, www certificate mismatch, HTTP 200 without redirect.",
        "dns": zone(), "rdap": rdap(337), "args": MARKER,
        "primary": "UP",
        "expect": {("dns", DOMAIN, None): "PASS", ("dns", WWW, None): "PASS",
                   ("https", DOMAIN, LOCAL): "PASS", ("tls", DOMAIN, LOCAL): "PASS",
                   ("https", WWW, LOCAL): "BLOCKED", ("tls", WWW, LOCAL): "FAIL",
                   ("http", DOMAIN, LOCAL): "OBSERVED", ("http", WWW, LOCAL): "OBSERVED",
                   ("mail_dns", DOMAIN, None): "OBSERVED",
                   ("registration", DOMAIN, None): "PASS"},
    },
    "apex_http_error": {
        "doc": "Apex answers 503; registry lookup returns 404.",
        "dns": zone(), "rdap": rdap(raw="not found", status=404), "args": MARKER,
        "responses": {f"https {DOMAIN}": {"status": 503, "body": "busy"}},
        "primary": "DOWN",
        "expect": {("https", DOMAIN, LOCAL): "FAIL",
                   ("registration", DOMAIN, None): "UNKNOWN"},
    },
    "marker_missing": {
        "doc": "Apex 200 without the marker; registry answer has no expiry.",
        "dns": zone(), "rdap": rdap(None), "args": MARKER,
        "responses": {f"https {DOMAIN}": {"body": "<html>Maintenance</html>"}},
        "primary": "DOWN",
        "expect": {("https", DOMAIN, LOCAL): "FAIL",
                   ("registration", DOMAIN, None): "UNKNOWN"},
    },
    "expiry_warnings": {
        "doc": "Certificate and registration expire in 10 days.",
        "dns": zone(), "rdap": rdap(10), "args": MARKER, "cert": "apex_expiring",
        "primary": "DEGRADED",
        "expect": {("https", DOMAIN, LOCAL): "PASS", ("tls", DOMAIN, LOCAL): "WARNING",
                   ("registration", DOMAIN, None): "WARNING"},
    },
    "partial_addresses": {
        "doc": "One of two apex addresses refuses connections.",
        "dns": zone(**{DOMAIN: {"A": {"answers": [LOCAL, "127.0.0.9"]}}}),
        "rdap": rdap(337), "args": MARKER,
        "primary": "DEGRADED", "accepted": 1,
        "expect": {("https", DOMAIN, LOCAL): "PASS", ("https", DOMAIN, "127.0.0.9"): "FAIL",
                   ("tls", DOMAIN, "127.0.0.9"): "FAIL", ("http", DOMAIN, "127.0.0.9"): "FAIL"},
    },
    "www_no_address": {
        "doc": "www resolves to nothing; its web checks are blocked.",
        "dns": zone(**{WWW: {"A": {"answers": []}}}), "rdap": rdap(337), "args": MARKER,
        "primary": "UP",
        "expect": {("dns", WWW, None): "FAIL", ("https", WWW, None): "BLOCKED",
                   ("tls", WWW, None): "BLOCKED", ("http", WWW, None): "BLOCKED"},
    },
    "apex_nxdomain": {
        "doc": "The domain does not resolve at all.",
        "dns": {DOMAIN: {t: NXDOMAIN for t in ("A", "AAAA", "CNAME", "NS", "MX",
                                                "TXT", "CAA", "DS")},
                WWW: {t: NXDOMAIN for t in ("A", "AAAA", "CNAME")},
                f"_dmarc.{DOMAIN}": {"TXT": NXDOMAIN}},
        "rdap": rdap(337), "args": MARKER,
        "primary": "DOWN",
        "expect": {("dns", DOMAIN, None): "FAIL", ("https", DOMAIN, None): "BLOCKED",
                   ("mail_dns", DOMAIN, None): "OBSERVED"},
    },
    "dns_no_reply": {
        "doc": "AAAA and MX queries get no reply; IPv4 still works.",
        "dns": zone(**{DOMAIN: {"AAAA": {"no_reply": True}, "MX": {"no_reply": True}}}),
        "rdap": rdap(337), "args": MARKER,
        "primary": "UP",
        "expect": {("dns", DOMAIN, None): "WARNING", ("https", DOMAIN, LOCAL): "PASS",
                   ("mail_dns", DOMAIN, None): "UNKNOWN"},
    },
    "redirects_enforced": {
        "doc": "Redirect rules on, and every redirect goes to the apex over HTTPS.",
        "dns": zone(), "rdap": rdap(337), "args": MARKER + REDIRECT_ARGS,
        "cert": "apex_and_www",
        "responses": {f"http {DOMAIN}": {"status": 301, "location": CANONICAL},
                      f"http {WWW}": {"status": 301, "location": CANONICAL},
                      f"https {WWW}": {"status": 308, "location": CANONICAL}},
        "primary": "UP",
        "expect": {("https", WWW, LOCAL): "PASS", ("tls", WWW, LOCAL): "PASS",
                   ("http", DOMAIN, LOCAL): "PASS", ("http", WWW, LOCAL): "PASS"},
    },
    "redirects_missing": {
        "doc": "Redirect rules on, but nothing redirects.",
        "dns": zone(), "rdap": rdap(337), "args": MARKER + REDIRECT_ARGS,
        "cert": "apex_and_www",
        "primary": "UP",
        "expect": {("https", WWW, LOCAL): "FAIL", ("http", DOMAIN, LOCAL): "FAIL",
                   ("http", WWW, LOCAL): "FAIL"},
    },
    "dual_stack": {
        "doc": "IPv4 and IPv6 addresses for both names.",
        "dns": zone(**{DOMAIN: {"AAAA": {"answers": ["::1"]}},
                       WWW: {"AAAA": {"answers": ["::1"]}}}),
        "rdap": rdap(337), "args": MARKER, "needs_ipv6": True,
        "primary": "UP",
        "expect": {("https", DOMAIN, "::1"): "PASS", ("https", DOMAIN, LOCAL): "PASS",
                   ("tls", WWW, "::1"): "FAIL", ("http", WWW, "::1"): "OBSERVED"},
    },
    "no_www": {
        "doc": "Probe only: --no-www leaves www out entirely.",
        "dns": zone(), "rdap": rdap(337), "args": MARKER,
        "probe_args": ["--no-www"], "probe_only": True,
        "primary": "UP",
        "expect": {("https", DOMAIN, LOCAL): "PASS"},
    },
    "checks_subset": {
        "doc": "Probe only: --checks runs just the named checks.",
        "dns": zone(), "rdap": rdap(337), "args": MARKER,
        "probe_args": ["--checks", "registration,dns"], "probe_only": True,
        "expect": {("dns", DOMAIN, None): "PASS", ("registration", DOMAIN, None): "PASS"},
    },
    "dispatched": {
        "doc": "The dispatcher runs the real probe with the configured options.",
        "dns": zone(), "rdap": rdap(337), "now": "2026-11-25T10:00:00Z",
        "dispatch_config": {
            "schema": "infraguard.domain-config", "schema_version": 1, "revision": 7,
            "timezone": "UTC",
            "domains": [{"domain": DOMAIN, "marker": "Vivek Shyam", "include_www": False}]},
    },
    "saved_all_checks": {
        "doc": "A saved draft with all six checks on their default schedules, added to an "
               "existing file; four dispatcher minutes, the apex failing at 09:01.",
        "dns": zone(), "rdap": rdap(337), "cert": "apex_and_www",
        "seed": SEED_CONFIG,
        "draft": {"domain": DOMAIN, "notifications": {"channel": "none"}},
        "dispatch_runs": [
            {"now": minute("09:00")},
            {"now": minute("09:01"),
             "responses": {f"https {DOMAIN}": {"status": 503, "body": "busy"}}},
            {"now": minute("09:15")},
            {"now": minute("09:30")}],
    },
    "saved_lifecycle_draft": {
        "doc": "The lifecycle test's saved draft (http and mail_dns off), run at the "
               "minutes those two checks would be due.",
        "dns": zone(), "rdap": rdap(337), "cert": "apex_and_www",
        "draft": LIFECYCLE_DRAFT,
        "dispatch_runs": [{"now": minute("09:15")}, {"now": minute("09:30")}],
    },
}


def sandbox_available():
    if not all(shutil.which(tool) for tool in ("unshare", "ip", "mount", "openssl",
                                               "jq", "curl", "timeout")):
        return False
    try:
        return subprocess.run(["unshare", "-rnm", "true"], capture_output=True,
                              timeout=10, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def rows(doc):
    return {(o["check"], o["endpoint"], o["target"]): o for o in doc["observations"]}


@unittest.skipUnless(sandbox_available(), "needs unshare -rnm, ip, openssl, jq and curl")
class FixtureScenarios(unittest.TestCase):
    results = None
    saved = None

    @classmethod
    def save_config(cls, root, name, spec):
        """Write the scenario's config with the real save backend, outside
        the namespace, into a temporary etc/ and state/."""
        etc, state = root / name / "etc", root / name / "state"
        etc.mkdir(parents=True)
        state.mkdir()
        config = etc / "domains.json"
        expected = 0
        if "seed" in spec:
            config.write_text(json.dumps(spec["seed"], indent=2) + "\n")
            config.chmod(0o644)
            expected = spec["seed"]["revision"]
        result = domain_setup_save.save(
            copy.deepcopy(spec["draft"]), config_path=config, state_dir=state,
            actor=SAVE_ACTOR, request_id=f"probe-fixture-{name}",
            expected_revision=expected, now=SAVE_NOW)
        if result["status"] != "saved":
            raise AssertionError(f"{name}: save refused: {result}")
        return {"path": config, "result": result, "bytes": config.read_bytes()}

    @classmethod
    def setUpClass(cls):
        cls.saved = {}
        with tempfile.TemporaryDirectory() as tmp:
            for name, spec in SCENARIOS.items():
                if "draft" in spec:
                    cls.saved[name] = cls.save_config(Path(tmp), name, spec)
            payload = [{"name": name, **{k: v for k, v in spec.items()
                                         if k in ("dns", "rdap", "args", "responses", "cert",
                                                  "needs_ipv6", "probe_args", "probe_only",
                                                  "dispatch_config", "now", "dispatch_runs")}}
                       for name, spec in SCENARIOS.items()]
            for entry in payload:
                if entry["name"] in cls.saved:
                    entry["dispatch_config_file"] = str(cls.saved[entry["name"]]["path"])
            scenarios, out = Path(tmp) / "scenarios.json", Path(tmp) / "out.json"
            scenarios.write_text(json.dumps(payload))
            subprocess.run(["unshare", "-rnm", sys.executable, "-I", str(SANDBOX),
                            str(scenarios), str(out)], check=True, timeout=600)
            cls.results = json.loads(out.read_text())
            for saved in cls.saved.values():
                saved["after"] = saved["path"].read_bytes()

    def check_scenario(self, name):
        spec, result = SCENARIOS[name], self.results[name]
        if "skipped" in result:
            self.skipTest(result["skipped"])
        probe = result["probe"]
        self.assertEqual(probe["rc"], 0, probe["stderr"])
        doc = probe["document"]
        self.assertIsNotNone(doc, probe["stdout"])
        self.assertEqual(observation_contract.validate(doc), [])

        found = rows(doc)
        for key, outcome in spec["expect"].items():
            self.assertIn(key, found, f"missing row {key}")
            self.assertEqual(found[key]["outcome"], outcome,
                             f"{key}: {found[key]['reason']}")
        if "primary" in spec:
            self.assertEqual(parity.primary_status(doc), spec["primary"])

        if spec.get("probe_only"):
            return doc
        python = result["python"]
        self.assertEqual(python["rc"], 0, python["stderr"])
        self.assertEqual(python["document"]["primary_status"], spec["primary"])
        mismatches, accepted = parity.compare(python["document"], doc)
        self.assertEqual(mismatches, [])
        self.assertEqual(len(accepted), spec.get("accepted", 0), accepted)
        return doc

    def test_pilot(self):
        doc = self.check_scenario("pilot")
        www = rows(doc)["tls", WWW, LOCAL]["evidence"]
        self.assertIn("hostname mismatch", www["error"])
        apex = rows(doc)["https", DOMAIN, LOCAL]["evidence"]
        self.assertEqual((apex["code"], apex["marker_found"], apex["stage"]), (200, True, "http"))
        self.assertEqual(rows(doc)["https", WWW, LOCAL]["evidence"]["stage"], "tls")
        self.assertEqual(doc["slot"], "2026-11-25T10:00:00Z")
        self.assertEqual(doc["endpoints"], [DOMAIN, WWW])

    def test_apex_http_error(self):
        doc = self.check_scenario("apex_http_error")
        self.assertIn("404", rows(doc)["registration", DOMAIN, None]["evidence"]["error"])

    def test_marker_missing(self):
        doc = self.check_scenario("marker_missing")
        self.assertIs(rows(doc)["https", DOMAIN, LOCAL]["evidence"]["marker_found"], False)

    def test_expiry_warnings(self):
        doc = self.check_scenario("expiry_warnings")
        self.assertEqual(rows(doc)["tls", DOMAIN, LOCAL]["evidence"]["days_remaining"], 9)
        self.assertEqual(rows(doc)["registration", DOMAIN, None]["evidence"]["days_remaining"], 10)

    def test_partial_addresses(self):
        doc = self.check_scenario("partial_addresses")
        self.assertEqual(rows(doc)["https", DOMAIN, "127.0.0.9"]["evidence"]["stage"], "connect")

    def test_www_no_address(self):
        self.check_scenario("www_no_address")

    def test_apex_nxdomain(self):
        doc = self.check_scenario("apex_nxdomain")
        self.assertEqual(rows(doc)["dns", DOMAIN, None]["evidence"]["records"]["A"]["status"],
                         "NXDOMAIN")

    def test_dns_no_reply(self):
        doc = self.check_scenario("dns_no_reply")
        aaaa = rows(doc)["dns", DOMAIN, None]["evidence"]["records"]["AAAA"]
        self.assertEqual(aaaa["status"], "ERROR")
        self.assertIn("no servers could be reached", aaaa["error"])

    def test_redirects_enforced(self):
        self.check_scenario("redirects_enforced")

    def test_redirects_missing(self):
        self.check_scenario("redirects_missing")

    def test_dual_stack(self):
        self.check_scenario("dual_stack")

    def test_no_www(self):
        doc = self.check_scenario("no_www")
        self.assertEqual(doc["endpoints"], [DOMAIN])
        self.assertFalse([o for o in doc["observations"] if o["endpoint"] == WWW])

    def test_checks_subset(self):
        doc = self.check_scenario("checks_subset")
        self.assertEqual(doc["checks"], ["dns", "registration"])
        self.assertEqual({o["check"] for o in doc["observations"]}, {"dns", "registration"})

    def test_dispatched(self):
        result = self.results["dispatched"]["dispatch"]
        self.assertEqual(result["rc"], 0, result["stderr"])
        self.assertEqual(len(result["documents"]), 1, result["stderr"])
        doc = result["documents"][0]
        self.assertEqual(observation_contract.validate(doc), [])
        self.assertEqual((doc["slot"], doc["checks"], doc["config_revision"], doc["endpoints"]),
                         ("2026-11-25T10:00:00Z", ["dns", "https", "tls"], 7, [DOMAIN]))
        self.assertEqual(rows(doc)["https", DOMAIN, LOCAL]["evidence"]["marker_found"], True)
        self.assertEqual(parity.primary_status(doc), "UP")
        minutes = [f"2026-11-25T10:0{m}:00Z" for m in (1, 2, 3)]
        self.assertEqual(doc["next_slots"], {
            "dns": minutes, "https": minutes,
            "tls": [f"2026-11-25T{h}:00:00Z" for h in (11, 12, 13)]})

    def saved_runs(self, name):
        """The saved config (parsed) and, per dispatcher run, the documents
        for DOMAIN and for any other domain."""
        saved, runs = self.saved[name], self.results[name]["runs"]
        self.assertEqual(saved["after"], saved["bytes"], "the dispatcher left the file as saved")
        self.assertEqual([r["now"] for r in runs],
                         [s["now"] for s in SCENARIOS[name]["dispatch_runs"]])
        out = []
        for run in runs:
            self.assertEqual(run["rc"], 0, run["stderr"])
            self.assertNotIn(" ERROR ", run["stderr"])
            mine = [d for d in run["documents"] if d["domain"] == DOMAIN]
            others = [d for d in run["documents"] if d["domain"] != DOMAIN]
            self.assertEqual(len(mine), 1, f"{run['now']}: one probe run per minute "
                                           f"(all due checks share it)\n{run['stderr']}")
            for doc in run["documents"]:
                self.assertEqual(observation_contract.validate(doc), [], doc["domain"])
                self.assertEqual((doc["slot"], doc["config_revision"], doc["probe_label"]),
                                 (run["now"], saved["result"]["revision"], "local"))
            out.append((run, mine[0], others))
        return json.loads(saved["bytes"]), out

    def test_saved_all_checks(self):
        config, runs = self.saved_runs("saved_all_checks")
        # What the save wrote: the seeded domain kept, revision 41 -> 42,
        # every check enabled with the wizard's default schedule.
        self.assertEqual(self.saved["saved_all_checks"]["result"]["revision"], 42)
        self.assertEqual((config["revision"], [d["domain"] for d in config["domains"]]),
                         (42, [SEED_DOMAIN, DOMAIN]))
        self.assertEqual(config["domains"][0], SEED_CONFIG["domains"][0])
        self.assertEqual(config["domains"][1]["checks"],
                         {c: {"enabled": True, "schedule": domain_setup.DEFAULT_SCHEDULES[c]}
                          for c in CHECKS})

        # Each minute ran exactly the checks whose saved schedule is due.
        self.assertEqual([doc["checks"] for _, doc, _ in runs], [
            ["dns", "https", "tls", "registration"],   # 09:00
            ["dns", "https"],                          # 09:01
            ["dns", "https", "http"],                  # 09:15
            ["dns", "https", "mail_dns"]])             # 09:30
        self.assertEqual({c for _, doc, _ in runs for c in doc["checks"]}, set(CHECKS))
        for _, doc, _ in runs:
            self.assertEqual(doc["endpoints"], [DOMAIN, WWW])
            self.assertEqual({o["check"] for o in doc["observations"]}, set(doc["checks"]))
        # The seeded domain ran alongside, with only its enabled checks.
        for _, _, others in runs:
            self.assertEqual([(d["domain"], d["checks"]) for d in others],
                             [(SEED_DOMAIN, ["dns", "https"])])

        # Next slots follow the saved schedules.
        every_minute = lambda hh, mm: [minute(f"{hh}:{mm + k:02d}") for k in (1, 2, 3)]  # noqa: E731
        self.assertEqual(runs[0][1]["next_slots"], {
            "dns": every_minute("09", 0), "https": every_minute("09", 0),
            "tls": [minute(f"{h}:00") for h in (10, 11, 12)],
            "registration": [minute("09:00", day) for day in (26, 27, 28)]})
        self.assertEqual(runs[2][1]["next_slots"]["http"],
                         [minute(f"{h}:15") for h in (10, 11, 12)])
        self.assertEqual(runs[3][1]["next_slots"]["mail_dns"],
                         [minute(f"{h}:30") for h in (10, 11, 12)])

        # Real local results: pass, apex failure (HTTP 503), recovery.
        first, failed, recovered, last = (rows(doc) for _, doc, _ in runs)
        for key in [("dns", DOMAIN, None), ("dns", WWW, None), ("https", DOMAIN, LOCAL),
                    ("tls", DOMAIN, LOCAL), ("tls", WWW, LOCAL), ("registration", DOMAIN, None)]:
            self.assertEqual(first[key]["outcome"], "PASS", (key, first[key]["reason"]))
        # No www redirect rule is saved, so www HTTPS is observed, not graded.
        www = ("https", WWW, LOCAL)
        for doc_rows in (first, failed):
            self.assertEqual((doc_rows[www]["outcome"], doc_rows[www]["evidence"]["code"]),
                             ("OBSERVED", 200), doc_rows[www]["reason"])
        apex = ("https", DOMAIN, LOCAL)
        self.assertEqual((failed[apex]["outcome"], failed[apex]["evidence"]["code"]),
                         ("FAIL", 503), failed[apex]["reason"])
        self.assertEqual((recovered[apex]["outcome"], recovered[apex]["evidence"]["code"]),
                         ("PASS", 200), recovered[apex]["reason"])
        for host in (DOMAIN, WWW):
            http = recovered["http", host, LOCAL]
            self.assertEqual((http["outcome"], http["evidence"]["code"]), ("OBSERVED", 200),
                             http["reason"])
        self.assertEqual(last["mail_dns", DOMAIN, None]["outcome"], "OBSERVED")
        self.assertEqual([parity.primary_status(doc) for _, doc, _ in runs],
                         ["UP", "DOWN", "UP", "UP"])
        # The gap between 09:01 and 09:15 is reported, not backfilled.
        self.assertIn(f"{DOMAIN} dns: 13 scheduled slot(s) since {minute('09:01')} were not run",
                      runs[2][0]["stderr"])

    def test_saved_lifecycle_draft(self):
        config, runs = self.saved_runs("saved_lifecycle_draft")
        self.assertEqual(config["revision"], 1)
        checks = config["domains"][0]["checks"]
        self.assertEqual({c for c in CHECKS if not checks[c]["enabled"]}, {"http", "mail_dns"})
        self.assertEqual((checks["http"]["schedule"], checks["mail_dns"]["schedule"]),
                         ("15 * * * *", "30 * * * *"), "disabled, not unscheduled")
        # 09:15 and 09:30 are when http and mail_dns would be due.
        for _, doc, others in runs:
            self.assertEqual(others, [])
            self.assertEqual(doc["checks"], ["dns", "https"])
            self.assertEqual(set(doc["next_slots"]), {"dns", "https"})
            self.assertFalse([o for o in doc["observations"]
                              if o["check"] in ("http", "mail_dns")])
            self.assertEqual(rows(doc)["https", DOMAIN, LOCAL]["outcome"], "PASS")
            self.assertEqual(parity.primary_status(doc), "UP")

    def test_every_scenario_is_tested(self):
        tested = {name[len("test_"):] for name in dir(self) if name.startswith("test_")}
        self.assertEqual(set(SCENARIOS) - tested, set())


class UsageErrors(unittest.TestCase):
    """Rejected before any network access."""

    def run_probe(self, *args):
        return subprocess.run([str(PROBE), *args], capture_output=True, text=True,
                              timeout=10, check=False)

    def test_rejected_arguments_exit_2(self):
        cases = [
            ["--domain", "example.org"],
            ["--domain", "-bad.com"],
            ["--checks", "dns,ping"],
            ["--checks", ""],
            ["--slot", "2026-11-25T10:00:30Z"],
            ["--slot", "2026-02-30T10:00:00Z"],
            ["--marker", ""],
            ["--marker", "two\nlines"],
            ["--dkim-selector", "bad selector"],
            ["--probe-label", "has space"],
            ["--unknown"],
            ["--domain"],
            ["--next-slots", "dns=2026-11-25T10:01:00Z"],
            ["--slot", "2026-11-25T10:00:00Z", "--next-slots", "dns=2026-11-25T09:59:00Z"],
            ["--slot", "2026-11-25T10:00:00Z", "--checks", "dns",
             "--next-slots", "tls=2026-11-25T11:00:00Z"],
            ["--slot", "2026-11-25T10:00:00Z", "--next-slots",
             "dns=2026-11-25T10:01:00Z,2026-11-25T10:02:00Z,2026-11-25T10:03:00Z,2026-11-25T10:04:00Z"],
        ]
        for args in cases:
            with self.subTest(args=args):
                result = self.run_probe(*args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")

    def test_help(self):
        result = self.run_probe("--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("--checks", result.stdout)


class ContractValidator(unittest.TestCase):
    def valid(self):
        return {
            "schema": "infraguard.domain-observations", "schema_version": 1,
            "producer": {"name": "infraguard-domain-probe", "version": "0.1.0"},
            "probe_label": "local", "config_revision": 3, "next_slots": None,
            "domain": DOMAIN, "primary_endpoint": DOMAIN,
            "endpoints": [DOMAIN, WWW], "slot": "2026-11-25T10:00:00Z",
            "started_at": "2026-11-25T10:00:00Z", "finished_at": "2026-11-25T10:00:02Z",
            "checks": ["https"],
            "observations": [{
                "check": "https", "endpoint": DOMAIN, "target": LOCAL, "outcome": "PASS",
                "reason": "HTTP 200", "observed_at": "2026-11-25T10:00:01Z",
                "evidence": {"url": CANONICAL, "stage": "http", "code": 200, "redirect": None,
                             "expected_code": 200, "expected_redirect": None,
                             "marker_found": True, "timing_ms": {"total": 7.1}}}],
        }

    def test_valid_document(self):
        self.assertEqual(observation_contract.validate(self.valid()), [])

    def test_rejections(self):
        def change(fn):
            doc = self.valid()
            fn(doc)
            return doc
        obs = lambda d: d["observations"][0]  # noqa: E731
        cases = {
            "unknown version": change(lambda d: d.update(schema_version=2)),
            "revision not an integer": change(lambda d: d.update(config_revision="3")),
            "next slot not after slot": change(lambda d: d.update(
                next_slots={"https": ["2026-11-25T09:59:00Z"]})),
            "next slots for unrequested check": change(lambda d: d.update(
                next_slots={"tls": ["2026-11-25T11:00:00Z"]})),
            "next slots out of order": change(lambda d: d.update(
                next_slots={"https": ["2026-11-25T10:02:00Z", "2026-11-25T10:01:00Z"]})),
            "extra field": change(lambda d: d.update(extra=1)),
            "slot not a minute": change(lambda d: d.update(slot="2026-11-25T10:00:05Z")),
            "finished before started": change(lambda d: d.update(finished_at="2026-11-25T09:59:59Z")),
            "unrequested check": change(lambda d: obs(d).update(check="tls")),
            "bad outcome": change(lambda d: obs(d).update(outcome="UP")),
            "foreign endpoint": change(lambda d: obs(d).update(endpoint="example.com")),
            "target not an IP": change(lambda d: obs(d).update(target="host;rm")),
            "null target not blocked": change(lambda d: obs(d).update(target=None)),
            "bad status code": change(lambda d: obs(d)["evidence"].update(code=0)),
            "duplicate row": change(lambda d: d["observations"].append(obs(d))),
            "too many rows": change(lambda d: d["observations"].extend(
                dict(obs(d), target=f"10.0.0.{i}") for i in range(64))),
            "oversized string": change(lambda d: obs(d).update(reason="x" * 5000)),
        }
        for label, doc in cases.items():
            with self.subTest(label):
                self.assertNotEqual(observation_contract.validate(doc), [])


if __name__ == "__main__":
    unittest.main()
