"""Domain setup preview (master/domain_setup.py).

Most tests call the real domain-monitor/domain-dispatch.sh with a fixed
clock. The timeout and malformed-output tests swap in a stand-in
dispatcher. Offline; nothing is saved.

    python3 -m unittest tests.test_domain_setup -v
"""

import calendar
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))

import domain_setup  # noqa: E402

NOW = calendar.timegm(time.strptime("2026-11-30T10:00Z", "%Y-%m-%dT%H:%MZ"))


def draft(**overrides):
    value = {"domain": "vivekshyamm.com"}
    value.update(overrides)
    return value


class FakeDispatcher:
    """A stand-in dispatch script in a temporary directory."""

    def __init__(self, test, body):
        self.dir = tempfile.TemporaryDirectory()
        test.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "domain-dispatch.sh"
        self.path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
        self.path.chmod(0o755)
        patcher = patch.object(domain_setup, "DISPATCH", self.path)
        patcher.start()
        test.addCleanup(patcher.stop)


class NormalizeTests(unittest.TestCase):
    def test_defaults_give_a_v1_config_with_every_check(self):
        result = domain_setup.preview(draft(), NOW)
        self.assertTrue(result["valid"], result["errors"])
        config = result["config"]
        self.assertEqual((config["schema"], config["schema_version"]),
                         ("infraguard.domain-config", 1))
        self.assertEqual(config["timezone"], "UTC")
        checks = config["domains"][0]["checks"]
        self.assertEqual(list(checks), list(domain_setup.CHECKS))
        self.assertEqual({name: c["schedule"] for name, c in checks.items()},
                         domain_setup.DEFAULT_SCHEDULES)
        self.assertTrue(all(c["enabled"] for c in checks.values()))
        self.assertEqual(result["errors"], {step: [] for step in domain_setup.STEPS})

    def test_host_name_is_trimmed_and_lowercased(self):
        result = domain_setup.preview(draft(domain="  VivekShyamm.COM. "), NOW)
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["config"]["domains"][0]["domain"], "vivekshyamm.com")
        self.assertEqual(result["target"]["url"], "https://vivekshyamm.com/")

    def test_invalid_hosts_are_domain_errors_and_run_nothing(self):
        for host in ["", "example.org", "https://example.com/", "www.example.com",
                     "-bad.com", "a..com", "exa mple.com", "Key.com", "a" * 300 + ".com",
                     None, 42]:
            with self.subTest(host=host), patch.object(domain_setup, "_run") as run:
                result = domain_setup.preview(draft(domain=host), NOW)
                self.assertFalse(result["valid"])
                self.assertEqual(len(result["errors"]["domain"]), 1, result["errors"])
                self.assertIsNone(result["config"])
                run.assert_not_called()

    def test_www_toggle(self):
        on = domain_setup.preview(draft(include_www=True), NOW)
        off = domain_setup.preview(draft(include_www=False), NOW)
        self.assertEqual(on["target"]["hostnames"], ["vivekshyamm.com", "www.vivekshyamm.com"])
        self.assertTrue(on["config"]["domains"][0]["include_www"])
        self.assertTrue(off["valid"], off["errors"])
        self.assertEqual(off["target"]["hostnames"], ["vivekshyamm.com"])
        self.assertIs(off["config"]["domains"][0]["include_www"], False)
        bad = domain_setup.preview(draft(include_www="no"), NOW)
        self.assertEqual(bad["errors"]["domain"], ["include_www: must be true or false"])

    def test_primary_https_cannot_be_disabled(self):
        with patch.object(domain_setup, "_run") as run:
            result = domain_setup.preview(draft(checks={"https": {"enabled": False}}), NOW)
        self.assertFalse(result["valid"])
        self.assertEqual(result["errors"]["schedules"],
                         ["checks.https.enabled: primary HTTPS cannot be disabled"])
        self.assertIsNone(result["config"])
        run.assert_not_called()

    def test_unknown_fields_are_refused_by_owning_step(self):
        result = domain_setup.preview(draft(extra=1, checks={"ping": {}, "dns": {"every": 1}}), NOW)
        self.assertEqual(result["errors"]["review"], ["extra: unknown field"])
        self.assertEqual(result["errors"]["schedules"],
                         ["checks.ping: unknown field", "checks.dns.every: unknown field"])

    def test_draft_must_be_an_object(self):
        result = domain_setup.preview(["vivekshyamm.com"], NOW)
        self.assertEqual(result["errors"]["review"], ["draft: must be a JSON object"])


class ScheduleTests(unittest.TestCase):
    def test_next_runs_per_enabled_check_and_empty_for_disabled(self):
        result = domain_setup.preview(draft(checks={
            "tls": {"schedule": "0  */6 * * *"}, "mail_dns": {"enabled": False}}), NOW)
        self.assertTrue(result["valid"], result["errors"])
        runs = result["next_runs"]
        self.assertEqual(list(runs), list(domain_setup.CHECKS))
        self.assertEqual(runs["mail_dns"], [])
        self.assertEqual(result["config"]["domains"][0]["checks"]["tls"]["schedule"],
                         "0 */6 * * *")
        self.assertEqual([r["slot"] for r in runs["tls"]],
                         ["2026-11-30T12:00:00Z", "2026-11-30T18:00:00Z", "2026-12-01T00:00:00Z"])
        self.assertEqual(runs["dns"][0], {"slot": "2026-11-30T10:01:00Z",
                                          "local": "2026-11-30 10:01 UTC"})
        for name in ("dns", "https", "http", "registration"):
            self.assertEqual(len(runs[name]), 3, name)

    def test_invalid_cron_expressions(self):
        for expression in ["61 * * * *", "* * *", "@daily", "0 9 * * MON", "*/0 * * * *"]:
            with self.subTest(expression=expression):
                result = domain_setup.preview(draft(checks={"tls": {"schedule": expression}}), NOW)
                self.assertFalse(result["valid"])
                self.assertEqual(len(result["errors"]["schedules"]), 1, result["errors"])
                self.assertTrue(result["errors"]["schedules"][0].startswith(
                    f"checks.tls.schedule: '{expression}': "), result["errors"])
                self.assertEqual(result["errors"]["review"], [])

    def test_schedule_shape_is_checked_before_any_call(self):
        for expression in ["", "   ", "0 * * * *\n0 * * * *", "1" * 101, 5]:
            with self.subTest(expression=expression), patch.object(domain_setup, "_run") as run:
                result = domain_setup.preview(draft(checks={"dns": {"schedule": expression}}), NOW)
                self.assertEqual(result["errors"]["schedules"],
                                 ["checks.dns.schedule: one line of up to 100 characters"])
                run.assert_not_called()

    def test_never_matching_cron_expression(self):
        result = domain_setup.preview(draft(checks={"http": {"schedule": "0 0 30 2 *"}}), NOW)
        self.assertFalse(result["valid"])
        self.assertEqual(result["next_runs"]["http"], [])
        self.assertEqual(result["errors"]["schedules"],
                         ["checks.http.schedule: '0 0 30 2 *' has no run in the next 100 days"])

    def test_never_matching_schedule_on_a_disabled_check_is_not_previewed(self):
        result = domain_setup.preview(
            draft(checks={"http": {"enabled": False, "schedule": "0 0 30 2 *"}}), NOW)
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["next_runs"]["http"], [])

    def test_daylight_saving_timezone(self):
        after = calendar.timegm(time.strptime("2027-03-12T12:00Z", "%Y-%m-%dT%H:%MZ"))
        result = domain_setup.preview(draft(
            timezone="America/New_York", checks={"registration": {"schedule": "30 2 * * *"}}), after)
        self.assertTrue(result["valid"], result["errors"])
        # 02:30 does not exist on 14 March 2027 in New York: that day is skipped.
        self.assertEqual(result["next_runs"]["registration"], [
            {"slot": "2027-03-13T07:30:00Z", "local": "2027-03-13 02:30 EST"},
            {"slot": "2027-03-15T06:30:00Z", "local": "2027-03-15 02:30 EDT"},
            {"slot": "2027-03-16T06:30:00Z", "local": "2027-03-16 02:30 EDT"},
        ])
        self.assertEqual(result["config"]["timezone"], "America/New_York")

    def test_invalid_timezone(self):
        unknown = domain_setup.preview(draft(timezone="Mars/Olympus_Mons"), NOW)
        self.assertEqual(unknown["errors"]["schedules"], ["timezone: unknown zone 'Mars/Olympus_Mons'"])
        self.assertFalse(unknown["valid"])
        for zone in ["../etc/passwd", "Europe/London; id", "", 3]:
            with self.subTest(zone=zone), patch.object(domain_setup, "_run") as run:
                result = domain_setup.preview(draft(timezone=zone), NOW)
                self.assertEqual(result["errors"]["schedules"],
                                 ["timezone: must be a zone name such as Europe/London"])
                run.assert_not_called()


class NotificationTests(unittest.TestCase):
    def test_default_is_none(self):
        self.assertEqual(domain_setup.preview(draft(), NOW)["notifications"], {"channel": "none"})
        result = domain_setup.preview(draft(notifications={"channel": "none", "destination": "x"}), NOW)
        self.assertEqual(result["notifications"], {"channel": "none"})

    def test_telegram_shape(self):
        result = domain_setup.preview(draft(notifications={
            "channel": "telegram", "destination": " -1001234567890 "}), NOW)
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["notifications"], {
            "channel": "telegram", "connection": "default",
            "destination": "-1001234567890", "notify_on_recovery": True})

    def test_invalid_telegram_settings(self):
        result = domain_setup.preview(draft(notifications={
            "channel": "telegram", "connection": "Main Bot", "destination": "@channel",
            "notify_on_recovery": "yes"}), NOW)
        self.assertFalse(result["valid"])
        self.assertEqual(len(result["errors"]["notifications"]), 3, result["errors"])
        self.assertIsNone(result["notifications"])
        # Schedules are still previewed so the other steps stay useful.
        self.assertEqual(len(result["next_runs"]["dns"]), 3)
        other = domain_setup.preview(draft(notifications={"channel": "email"}), NOW)
        self.assertEqual(other["errors"]["notifications"],
                         ["notifications.channel: must be none or telegram"])

    def test_a_token_is_refused_and_never_echoed(self):
        token = "123456789:AAH0abcdefghijklmnopqrstuvwxyz012345"
        result = domain_setup.preview(draft(notifications={
            "channel": "telegram", "destination": "42", "token": token}), NOW)
        self.assertEqual(result["errors"]["notifications"], ["notifications.token: unknown field"])
        self.assertNotIn(token, json.dumps(result))


class BodyTests(unittest.TestCase):
    def test_oversized_input_is_refused_before_parsing(self):
        body = json.dumps(draft(pad="x" * domain_setup.MAX_DRAFT_BYTES))
        with patch.object(domain_setup, "_run") as run, \
                patch.object(domain_setup, "normalize") as normalize:
            result = domain_setup.preview_body(body, NOW)
        self.assertEqual(result["errors"]["review"],
                         [f"draft: larger than {domain_setup.MAX_DRAFT_BYTES} bytes"])
        self.assertFalse(result["valid"])
        run.assert_not_called()
        normalize.assert_not_called()

    def test_bad_bodies(self):
        for body in [b"{", b"\xff\xfe", b""]:
            with self.subTest(body=body):
                result = domain_setup.preview_body(body, NOW)
                self.assertEqual(result["errors"]["review"], ["draft: not valid JSON"])
        # Deep nesting inside the size limit is refused, not a crash.
        result = domain_setup.preview_body(b"[" * 8000 + b"]" * 8000, NOW)
        self.assertFalse(result["valid"])
        self.assertEqual(len(result["errors"]["review"]), 1)

    def test_valid_body(self):
        result = domain_setup.preview_body(json.dumps(draft()).encode(), NOW)
        self.assertTrue(result["valid"], result["errors"])


class DispatcherFailureTests(unittest.TestCase):
    def test_subprocess_timeout_stops_the_whole_group(self):
        fake = FakeDispatcher(self, 'sleep 30 & echo $! > "$(dirname "$0")/child.pid"; wait\n')
        pid_file = Path(fake.dir.name) / "child.pid"
        started = time.monotonic()
        with patch.object(domain_setup, "CALL_TIMEOUT", 1):
            # One shared schedule: a single call, which times out.
            result = domain_setup.preview(draft(checks={
                name: {"schedule": "* * * * *"} for name in domain_setup.CHECKS}), NOW)
        self.assertLess(time.monotonic() - started, 4)
        self.assertFalse(result["valid"])
        self.assertEqual(result["errors"]["review"], ["The schedule check timed out. Try again."])
        # The grandchild started by the dispatcher was killed with it.
        pid = int(pid_file.read_text())
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail("dispatcher grandchild survived the timeout")

    def test_total_budget_bounds_the_preview(self):
        FakeDispatcher(self, "sleep 30\n")
        started = time.monotonic()
        with patch.object(domain_setup, "CALL_TIMEOUT", 1), \
                patch.object(domain_setup, "TOTAL_TIMEOUT", 1.5):
            result = domain_setup.preview(draft(checks={
                name: {"schedule": f"{i} * * * *"} for i, name in enumerate(domain_setup.CHECKS)}), NOW)
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(result["errors"]["review"], ["The schedule check timed out. Try again."])

    def test_malformed_next_output(self):
        outputs = [
            "not json",
            '{"schedule": "* * * * *", "timezone": "UTC", "runs": "soon"}',
            '{"schedule": "0 1 * * *", "timezone": "UTC", "runs": []}',
            '{"schedule": "* * * * *", "timezone": "UTC", "runs": [{"slot": "tomorrow", "local": "x"}]}',
            '{"schedule": "* * * * *", "timezone": "UTC", "runs": ['
            + ",".join(['{"slot": "2026-11-30T10:01:00Z", "local": "2026-11-30 10:01 UTC"}'] * 4)
            + "]}",
        ]
        for output in outputs:
            with self.subTest(output=output[:40]):
                FakeDispatcher(self, f"cat <<'EOF'\n{output}\nEOF\n")
                result = domain_setup.preview(draft(checks={
                    name: {"schedule": "* * * * *"} for name in domain_setup.CHECKS}), NOW)
                self.assertFalse(result["valid"])
                self.assertEqual(result["errors"]["review"],
                                 ["The schedule check returned unexpected output."])
                self.assertEqual(result["errors"]["schedules"], [])

    def test_invalid_utf8_from_dispatcher(self):
        FakeDispatcher(self, r"printf '\377'" + "\n")
        result = domain_setup.preview(draft(), NOW)
        self.assertEqual(result["errors"]["review"],
                         ["The schedule check returned unexpected output."])

    def test_malformed_validate_output(self):
        # next answers correctly; validate exits 0 without its confirmation line.
        FakeDispatcher(self, r'''
if [[ "$1" == validate ]]; then echo "ok?"; exit 0; fi
printf '{"schedule":"%s","timezone":"UTC","runs":[{"slot":"2026-11-30T10:01:00Z","local":"2026-11-30 10:01 UTC"}]}\n' "$3"
''')
        result = domain_setup.preview(draft(), NOW)
        self.assertEqual(result["errors"]["review"],
                         ["The configuration check returned unexpected output."])

    def test_unexpected_exit_and_missing_dispatcher(self):
        FakeDispatcher(self, "echo boom >&2; exit 1\n")
        result = domain_setup.preview(draft(), NOW)
        self.assertEqual(result["errors"]["review"], ["The schedule check is unavailable."])
        with patch.object(domain_setup, "DISPATCH", Path("/nonexistent/domain-dispatch.sh")):
            result = domain_setup.preview(draft(), NOW)
        self.assertEqual(result["errors"]["review"], ["The schedule check is unavailable."])

    def test_validate_refusals_are_keyed_by_step(self):
        FakeDispatcher(self, r'''
if [[ "$1" == validate ]]; then
    printf '%s\n' "domains[0].domain: must be a lowercase registered .com name" \
        "timezone: unknown zone 'X'" "configuration.extra: unknown field" >&2
    exit 2
fi
printf '{"schedule":"%s","timezone":"UTC","runs":[{"slot":"2026-11-30T10:01:00Z","local":"2026-11-30 10:01 UTC"}]}\n' "$3"
''')
        result = domain_setup.preview(draft(), NOW)
        self.assertEqual(result["errors"]["domain"],
                         ["domains[0].domain: must be a lowercase registered .com name"])
        self.assertEqual(result["errors"]["schedules"], ["timezone: unknown zone 'X'"])
        self.assertEqual(result["errors"]["review"], ["configuration.extra: unknown field"])

    def test_calls_use_fixed_arguments_and_no_shell(self):
        with patch.object(domain_setup.subprocess, "Popen", wraps=subprocess.Popen) as popen:
            result = domain_setup.preview(draft(), NOW)
        self.assertTrue(result["valid"], result["errors"])
        commands = [call.args[0] for call in popen.call_args_list]
        # dns and https share the default schedule: five previews, one validate.
        self.assertEqual(len(commands), 6)
        for call in popen.call_args_list:
            self.assertNotIn("shell", call.kwargs)
            self.assertTrue(call.kwargs["start_new_session"])
            self.assertEqual(call.args[0][0], str(domain_setup.DISPATCH))
        self.assertEqual(commands[0][1:], ["next", "--schedule", "* * * * *", "--timezone", "UTC",
                                           "--count", "3", "--after", "2026-11-30T10:00Z"])
        self.assertEqual(commands[-1][1:3], ["validate", "--config"])
        # The temporary configuration is gone afterwards.
        self.assertFalse(Path(commands[-1][3]).exists())


if __name__ == "__main__":
    unittest.main()
