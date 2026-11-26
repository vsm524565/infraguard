"""Domain dispatcher, schedules and spool (domain-monitor/domain-dispatch.sh).

Offline: the probe and the submitter are small stand-in scripts, and the
clock is set with --now. Schedule previews are checked against an
independent brute-force cron matcher written here with zoneinfo.

    python3 -m unittest tests.test_domain_dispatch -v
"""

import copy
import datetime as dt
import fcntl
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
DISPATCH = ROOT / "domain-monitor" / "domain-dispatch.sh"
DOMAIN = "vivekshyamm.com"

FAKE_PROBE = r"""#!/bin/bash
# Records its arguments and prints a document carrying the slot.
dir="$(dirname "$0")"
printf '%s\n' "$*" >> "$dir/calls"
slot="" checks=""
while [[ $# -gt 0 ]]; do
    case "$1" in --slot) slot="$2"; shift ;; --checks) checks="$2"; shift ;; esac
    shift
done
# An orphan left running, like an openssl from a probe that timed out.
[[ -f "$dir/orphan" ]] && { sleep 5 & }
rc="$(cat "$dir/probe_rc" 2>/dev/null || echo 0)"
[[ "$rc" == 0 ]] || { echo "probe broke" >&2; exit "$rc"; }
printf '{"slot":"%s","checks":"%s"}\n' "$slot" "$checks"
"""

# Exit codes are taken one per call from submit_rc (default 0).
FAKE_SUBMITTER = r"""#!/bin/bash
dir="$(dirname "$0")"
doc="$(cat)"
rc=0
if [[ -s "$dir/submit_rc" ]]; then
    rc="$(head -n 1 "$dir/submit_rc")"
    sed -i '1d' "$dir/submit_rc"
fi
[[ "$rc" == sleep ]] && { sleep 5; exit 0; }
[[ "$rc" == 0 ]] && printf '%s\n' "$doc" >> "$dir/delivered"
[[ "$rc" == 0 ]] || echo "refused: bad document" >&2
exit "$rc"
"""

BASE_CONFIG = {
    "schema": "infraguard.domain-config", "schema_version": 1, "revision": 4,
    "timezone": "UTC", "probe_label": "local",
    "domains": [{"domain": DOMAIN, "marker": "Vivek Shyam"}],
}


class Workspace:
    """A state directory, configuration file and stand-in scripts."""

    def __init__(self, test):
        self.tmp = Path(tempfile.mkdtemp())
        test.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        for name, body in (("probe", FAKE_PROBE), ("submit", FAKE_SUBMITTER)):
            path = self.tmp / name
            path.write_text(body)
            path.chmod(0o755)
        self.config = self.tmp / "domains.json"
        self.write_config(BASE_CONFIG)
        self.env = {**os.environ, "INFRAGUARD_STATE_DIR": str(self.tmp / "state"),
                    "INFRAGUARD_DOMAIN_PROBE": str(self.tmp / "probe")}
        self.env.pop("INFRAGUARD_DOMAIN_SUBMITTER", None)

    def write_config(self, config):
        self.config.write_text(json.dumps(config))

    def run(self, command, *args, submitter=False, env=None):
        environment = dict(self.env, **(env or {}))
        if submitter:
            environment["INFRAGUARD_DOMAIN_SUBMITTER"] = str(self.tmp / "submit")
        return subprocess.run([str(DISPATCH), command, "--config", str(self.config), *args],
                              capture_output=True, text=True, env=environment,
                              timeout=60, check=False)

    def dispatch(self, now, **kwargs):
        return self.run("run", "--now", now, **kwargs)

    def calls(self):
        path = self.tmp / "calls"
        lines = path.read_text().splitlines() if path.exists() else []
        path.unlink(missing_ok=True)
        result = []
        for line in lines:
            words = line.split()
            result.append((words[words.index("--slot") + 1][11:16],
                           words[words.index("--checks") + 1]))
        return result

    def spool(self):
        directory = self.tmp / "state" / "domain" / "spool"
        return [json.loads(p.read_text())["slot"][11:16]
                for p in sorted(directory.glob("[0-9]*.json"))]

    def delivered(self):
        path = self.tmp / "delivered"
        return [json.loads(line)["slot"][11:16] for line in path.read_text().splitlines()] \
            if path.exists() else []


class Dispatch(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace(self)

    def test_first_run_groups_due_checks_into_one_probe_run(self):
        result = self.ws.dispatch("2026-11-25T10:00:00Z")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.ws.calls(), [("10:00", "dns,https,tls")])

    def test_probe_gets_configured_options(self):
        config = copy.deepcopy(BASE_CONFIG)
        config["domains"][0].update(include_www=False, require_http_redirect=True,
                                    dkim_selectors=["s1", "s2"])
        self.ws.write_config(config)
        self.ws.dispatch("2026-11-25T10:00:00Z")
        line = (self.ws.tmp / "calls").read_text()
        for expected in ("--next-slots dns=2026-11-25T10:01:00Z,2026-11-25T10:02:00Z,"
                         "2026-11-25T10:03:00Z",
                         "--next-slots tls=2026-11-25T11:00:00Z,2026-11-25T12:00:00Z,"
                         "2026-11-25T13:00:00Z",
                         "--no-www", "--require-http-redirect", "--dkim-selector s1",
                         "--dkim-selector s2", "--marker Vivek Shyam",
                         "--config-revision 4", "--probe-label local"):
            self.assertIn(expected, line)
        self.assertNotIn("--require-www-redirect", line)

    def test_a_slot_is_claimed_once(self):
        self.ws.dispatch("2026-11-25T10:00:00Z")
        self.ws.calls()
        self.ws.dispatch("2026-11-25T10:00:40Z")
        self.assertEqual(self.ws.calls(), [])
        self.ws.dispatch("2026-11-25T10:01:00Z")
        self.assertEqual(self.ws.calls(), [("10:01", "dns,https")])

    def test_late_run_inside_grace_runs_the_latest_slot(self):
        self.ws.dispatch("2026-11-25T10:59:00Z")
        self.ws.calls()
        result = self.ws.dispatch("2026-11-25T11:04:00Z")
        # tls (0 * * * *) still runs its 11:00 slot, in its own probe run.
        self.assertEqual(self.ws.calls(), [("11:00", "tls"), ("11:04", "dns,https")])
        self.assertIn("4 scheduled slot(s)", result.stderr)

    def test_slots_older_than_grace_are_reported_not_run(self):
        self.ws.dispatch("2026-11-25T10:00:00Z")
        self.ws.calls()
        result = self.ws.dispatch("2026-11-25T10:30:00Z")
        self.assertEqual(self.ws.calls(), [("10:30", "dns,https,mail_dns")])
        self.assertIn("dns: 29 scheduled slot(s) since 2026-11-25T10:00:00Z were not run",
                      result.stderr)
        # http (15 * * * *) never ran, so 10:15 is not reported for it.
        self.assertNotIn(" http:", result.stderr)

    def test_clock_moving_back_does_not_repeat_slots(self):
        self.ws.dispatch("2026-11-25T10:30:00Z")
        self.ws.calls()
        self.ws.dispatch("2026-11-25T10:20:00Z")
        self.assertEqual(self.ws.calls(), [])

    def test_disabled_check_never_runs(self):
        config = copy.deepcopy(BASE_CONFIG)
        config["domains"][0]["checks"] = {"mail_dns": {"enabled": False},
                                          "dns": {"schedule": "*/5 * * * *"}}
        self.ws.write_config(config)
        self.ws.dispatch("2026-11-25T10:30:00Z")
        self.assertEqual(self.ws.calls(), [("10:30", "dns,https")])
        self.ws.dispatch("2026-11-25T10:31:00Z")
        self.assertEqual(self.ws.calls(), [("10:31", "https")])

    def test_schedules_use_the_configured_timezone(self):
        config = copy.deepcopy(BASE_CONFIG)
        config["timezone"] = "Asia/Kolkata"
        self.ws.write_config(config)
        self.ws.dispatch("2026-11-25T03:30:00Z")  # 09:00 IST
        self.assertEqual(self.ws.calls(), [("03:30", "dns,https,tls,registration")])

    def test_held_lock_skips_the_run(self):
        self.ws.dispatch("2026-11-25T10:00:00Z")
        self.ws.calls()
        with open(self.ws.tmp / "state" / "domain" / "dispatch.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.ws.dispatch("2026-11-25T10:01:00Z")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.ws.calls(), [])
        # The grace window picks the slot up on the next run.
        self.ws.dispatch("2026-11-25T10:02:00Z")
        self.assertEqual(self.ws.calls(), [("10:02", "dns,https")])

    def test_orphan_of_the_probe_does_not_hold_the_lock(self):
        (self.ws.tmp / "orphan").touch()
        self.ws.dispatch("2026-11-25T10:00:00Z")
        self.ws.calls()
        result = self.ws.dispatch("2026-11-25T10:01:00Z")
        self.assertNotIn("previous run still active", result.stderr)
        self.assertEqual(self.ws.calls(), [("10:01", "dns,https")])

    def test_probe_failure_is_logged_and_the_slot_stays_claimed(self):
        (self.ws.tmp / "probe_rc").write_text("1")
        result = self.ws.dispatch("2026-11-25T10:00:00Z")
        self.assertEqual(result.returncode, 0)
        self.assertIn("probe exited 1: probe broke", result.stderr)
        self.assertEqual(self.ws.spool(), [])
        self.ws.calls()
        (self.ws.tmp / "probe_rc").write_text("0")
        self.ws.dispatch("2026-11-25T10:00:30Z")
        self.assertEqual(self.ws.calls(), [])

    def test_broken_configuration_stops_checks_but_not_delivery(self):
        self.ws.dispatch("2026-11-25T10:00:00Z")
        self.ws.calls()
        self.ws.config.write_text("{not json")
        result = self.ws.dispatch("2026-11-25T10:01:00Z", submitter=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("not valid JSON", result.stderr)
        self.assertEqual(self.ws.calls(), [])
        self.assertEqual(self.ws.delivered(), ["10:00"])

    def test_status(self):
        self.ws.dispatch("2026-11-25T10:00:00Z")
        result = self.ws.run("status", "--now", "2026-11-25T10:00:30Z")
        status = json.loads(result.stdout)
        rows = {row["check"]: row for row in status["checks"]}
        self.assertEqual(rows["tls"]["last_slot"], "2026-11-25T10:00:00Z")
        self.assertEqual(rows["tls"]["next_run"], "2026-11-25T11:00:00Z")
        self.assertIsNone(rows["registration"]["last_slot"])
        self.assertEqual(rows["registration"]["next_run"], "2026-11-26T09:00:00Z")
        self.assertEqual(status["spool"]["documents"], 1)
        self.assertEqual(status["spool"]["submitter"], "none")


class Spool(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace(self)

    def keep(self, *minutes, **kwargs):
        for minute in minutes:
            self.ws.dispatch(f"2026-11-25T10:{minute:02d}:00Z", **kwargs)
        self.ws.calls()

    def test_without_submitter_documents_stay(self):
        self.keep(0, 1, 2)
        self.assertEqual(self.ws.spool(), ["10:00", "10:01", "10:02"])

    def test_count_limit_drops_the_oldest(self):
        self.keep(0, 1, 2, 3, 4, env={"INFRAGUARD_DOMAIN_SPOOL_MAX_COUNT": "3"})
        self.assertEqual(self.ws.spool(), ["10:02", "10:03", "10:04"])

    def test_byte_limit_drops_the_oldest(self):
        self.keep(0, 1, 2)
        size = len((sorted((self.ws.tmp / "state/domain/spool").glob("*.json"))[0]).read_bytes())
        self.keep(3, env={"INFRAGUARD_DOMAIN_SPOOL_MAX_BYTES": str(size * 2)})
        self.assertEqual(self.ws.spool(), ["10:02", "10:03"])

    def test_age_limit_drops_expired(self):
        self.keep(0, 1)
        result = self.ws.dispatch("2026-11-25T10:05:00Z",
                                  env={"INFRAGUARD_DOMAIN_SPOOL_MAX_AGE": "200"})
        self.assertEqual(self.ws.spool(), ["10:05"])
        self.assertIn("2 document(s) dropped", result.stderr)

    def test_delivery_is_oldest_first_and_empties_the_spool(self):
        self.keep(0, 1, 2)
        (self.ws.tmp / "state/domain/spool/.half.json.tmp").write_text("{")
        result = self.ws.dispatch("2026-11-25T10:03:00Z", submitter=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ws.delivered(), ["10:00", "10:01", "10:02", "10:03"])
        self.assertEqual(self.ws.spool(), [])

    def test_unavailable_master_keeps_everything_for_later(self):
        self.keep(0, 1)
        (self.ws.tmp / "submit_rc").write_text("75\n")
        self.ws.dispatch("2026-11-25T10:02:00Z", submitter=True)
        self.assertEqual(self.ws.delivered(), [])
        self.assertEqual(self.ws.spool(), ["10:00", "10:01", "10:02"])
        self.ws.run("flush", "--now", "2026-11-25T10:02:30Z", submitter=True)
        self.assertEqual(self.ws.delivered(), ["10:00", "10:01", "10:02"])

    def test_refused_document_is_deleted_and_the_rest_sent(self):
        self.keep(0, 1)
        (self.ws.tmp / "submit_rc").write_text("1\n")
        result = self.ws.run("flush", "--now", "2026-11-25T10:01:30Z", submitter=True)
        self.assertIn("1 document(s) refused and deleted; last reason: refused: bad document",
                      result.stderr)
        self.assertEqual(self.ws.delivered(), ["10:01"])
        self.assertEqual(self.ws.spool(), [])

    def test_misconfigured_submitter_keeps_everything(self):
        self.keep(0, 1)
        (self.ws.tmp / "submit_rc").write_text("78\n")
        result = self.ws.run("flush", "--now", "2026-11-25T10:01:30Z", submitter=True)
        self.assertIn("ERROR domain-dispatch: submitter configuration: refused: bad document",
                      result.stderr)
        self.assertEqual(self.ws.spool(), ["10:00", "10:01"])

    def test_hanging_submitter_counts_as_unavailable(self):
        self.keep(0)
        (self.ws.tmp / "submit_rc").write_text("sleep\n")
        self.ws.run("flush", "--now", "2026-11-25T10:00:30Z", submitter=True,
                    env={"INFRAGUARD_DOMAIN_SUBMIT_TIMEOUT": "1"})
        self.assertEqual(self.ws.spool(), ["10:00"])

    def test_invalid_limits_are_rejected(self):
        result = self.ws.dispatch("2026-11-25T10:00:00Z",
                                  env={"INFRAGUARD_DOMAIN_SPOOL_MAX_COUNT": "0"})
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.ws.calls(), [])


class Configuration(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace(self)

    def test_example_configuration_is_valid(self):
        result = subprocess.run([str(DISPATCH), "validate", "--config",
                                 str(ROOT / "domain-monitor" / "domains.example.json")],
                                capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejections(self):
        def domain(**fields):
            config = copy.deepcopy(BASE_CONFIG)
            config["domains"][0].update(fields)
            return config

        cases = {
            "primary HTTPS cannot be disabled": domain(checks={"https": {"enabled": False}}),
            "minute field '61'": domain(checks={"tls": {"schedule": "61 * * * *"}}),
            "needs 5 fields": domain(checks={"tls": {"schedule": "@daily"}}),
            "checks.ping: unknown field": domain(checks={"ping": {}}),
            "domains[0].color: unknown field": domain(color="blue"),
            "must be a lowercase registered .com name": domain(domain="example.org"),
            "marker: one line": domain(marker="a\nb"),
            "include_www: must be true or false": domain(include_www="yes"),
            "dkim_selectors": domain(dkim_selectors=["bad selector"]),
            "unknown zone": dict(BASE_CONFIG, timezone="Mars/Olympus"),
            "unknown zone '../etc'": dict(BASE_CONFIG, timezone="../etc"),
            "revision: must be a whole number": dict(BASE_CONFIG, revision=0),
            "only 1 is supported": dict(BASE_CONFIG, schema_version=2),
            "listed more than once": dict(BASE_CONFIG, domains=BASE_CONFIG["domains"] * 2),
            "domains: must be a non-empty list": dict(BASE_CONFIG, domains=[]),
        }
        for expected, config in cases.items():
            with self.subTest(expected):
                self.ws.write_config(config)
                result = self.ws.run("validate")
                self.assertEqual(result.returncode, 2)
                self.assertIn(expected, result.stderr)


def reference_runs(expression, zone, after, count, days=100):
    """Brute-force Vixie cron in Python: the oracle for the Bash matcher."""
    fields = expression.split()
    limits = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]

    def expand(spec, low, high):
        values = set()
        for item in spec.split(","):
            rng, _, step = item.partition("/")
            step = int(step) if step else 1
            if rng == "*":
                a, b = low, high
            elif "-" in rng:
                a, b = map(int, rng.split("-"))
            else:
                a = int(rng)
                b = high if step != 1 or "/" in item else a
            values.update(range(a, b + 1, step))
        return values

    sets = [expand(f, *lim) for f, lim in zip(fields, limits)]
    if 7 in sets[4]:
        sets[4].add(0)
    day_and = fields[2].startswith("*") or fields[4].startswith("*")
    tz = ZoneInfo(zone)
    t = after.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    end = after + dt.timedelta(days=days)
    runs = []
    while t <= end and len(runs) < count:
        local = t.astimezone(tz)
        dow = (local.weekday() + 1) % 7
        dom_ok, dow_ok = local.day in sets[2], dow in sets[4]
        if (local.minute in sets[0] and local.hour in sets[1] and local.month in sets[3]
                and ((dom_ok and dow_ok) if day_and else (dom_ok or dow_ok))):
            runs.append(t.strftime("%Y-%m-%dT%H:%M:%SZ"))
        t += dt.timedelta(minutes=1)
    return runs


class SchedulePreview(unittest.TestCase):
    def preview(self, expression, zone="UTC", after="2026-11-25T10:00Z", count=3):
        result = subprocess.run([str(DISPATCH), "next", "--schedule", expression,
                                 "--timezone", zone, "--after", after, "--count", str(count)],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [run["slot"] for run in json.loads(result.stdout)["runs"]]

    def test_examples(self):
        self.assertEqual(self.preview("0 9 * * *", "Asia/Kolkata"),
                         ["2026-11-26T03:30:00Z", "2026-11-27T03:30:00Z",
                          "2026-11-28T03:30:00Z"])
        # Both day fields restricted: the 1st of the month or a Monday.
        self.assertEqual(self.preview("0 0 1 * 1"),
                         ["2026-11-30T00:00:00Z", "2026-12-01T00:00:00Z",
                          "2026-12-07T00:00:00Z"])
        # 01:30 happens twice when New York falls back on 1 November.
        self.assertEqual(self.preview("30 1 * * *", "America/New_York", "2026-10-31T12:00Z"),
                         ["2026-11-01T05:30:00Z", "2026-11-01T06:30:00Z",
                          "2026-11-02T06:30:00Z"])
        # 02:30 does not exist when New York springs forward on 14 March.
        self.assertEqual(self.preview("30 2 * * *", "America/New_York", "2027-03-13T12:00Z", 2),
                         ["2027-03-15T06:30:00Z", "2027-03-16T06:30:00Z"])
        self.assertEqual(self.preview("0 0 30 2 *"), [])

    def test_matches_reference_matcher(self):
        expressions = ["*/15 * * * *", "5-10/2 * * * *", "7 * * * 7", "0 9 * * 1-5",
                       "30 */6 * * *", "0 0 1,15 * *", "45 23 * 12 *", "0 12 * * 0,6",
                       "0 0 1 * 1", "15 3 31 * *", "0 2/5 * * *", "59 23 28-31 2 *"]
        cases = [("UTC", "2026-11-25T10:00Z"), ("Asia/Kolkata", "2026-12-30T20:00Z"),
                 ("America/New_York", "2027-03-12T00:00Z")]
        for expression in expressions:
            for zone, after in cases:
                with self.subTest(expression=expression, zone=zone):
                    start = dt.datetime.strptime(after, "%Y-%m-%dT%H:%MZ").replace(
                        tzinfo=dt.timezone.utc)
                    self.assertEqual(self.preview(expression, zone, after, 5),
                                     reference_runs(expression, zone, start, 5))

    def test_invalid_expressions(self):
        for expression in ("61 * * * *", "* * * *", "*/0 * * * *", "1,,2 * * * *",
                           "5-1 * * * *", "0 0 * * 8", "1/2/3 * * * *", "mon * * * *",
                           "0 0 0 * *", "0 0 * 13 *", "* * * * * *"):
            with self.subTest(expression):
                result = subprocess.run([str(DISPATCH), "next", "--schedule", expression,
                                         "--timezone", "UTC"],
                                        capture_output=True, text=True, timeout=30, check=False)
                self.assertEqual(result.returncode, 2)
                self.assertIn("field", result.stderr)


if __name__ == "__main__":
    unittest.main()
