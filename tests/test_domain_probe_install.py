"""Domain probe installer (domain-monitor/install-probe.sh).

The real script runs with INFRAGUARD_PROBE_ROOT set to a temporary
directory. useradd, userdel, getent and chown are stand-ins that record
what they were asked to do, so no system user or file is changed.

    python3 -m unittest tests.test_domain_probe_install -v
"""

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "domain-monitor" / "install-probe.sh"

STUBS = {
    "useradd": 'echo "${@: -1}" >> "$STUB_LOG/users"; echo "useradd $*" >> "$STUB_LOG/calls"',
    "userdel": 'echo "userdel $*" >> "$STUB_LOG/calls"',
    "getent": 'grep -qx "${@: -1}" "$STUB_LOG/users" 2>/dev/null',
    "chown": 'echo "chown $*" >> "$STUB_LOG/calls"',
}


class Installer(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        self.root = self.tmp / "root"
        (self.root / "etc" / "cron.d").mkdir(parents=True)
        (self.root / "usr" / "local" / "lib").mkdir(parents=True)
        (self.root / "var" / "lib").mkdir(parents=True)
        self.log = self.tmp / "log"
        self.log.mkdir()
        stubs = self.tmp / "bin"
        stubs.mkdir()
        for name, body in STUBS.items():
            (stubs / name).write_text(f"#!/bin/bash\n{body}\n")
            (stubs / name).chmod(0o755)
        self.env = {**os.environ, "INFRAGUARD_PROBE_ROOT": str(self.root),
                    "STUB_LOG": str(self.log), "PATH": f"{stubs}:{os.environ['PATH']}"}

    def run_installer(self, *args):
        return subprocess.run([str(INSTALLER), *args], capture_output=True, text=True,
                              env=self.env, timeout=120, check=False)

    def install(self, *extra):
        return self.run_installer("install", "--master-url", "http://192.0.2.10:8080",
                                  "--domain", "vivekshyamm.com", "--marker", "Vivek Shyam", *extra)

    def path(self, absolute):
        return self.root / absolute.lstrip("/")

    def calls(self):
        path = self.log / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def test_fresh_install(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        programs = self.path("/usr/local/lib/infraguard-domain-probe")
        for name in ("domain-dispatch.sh", "schedule.sh", "spool.sh", "domain-probe.sh",
                     "domain-submit.py"):
            self.assertEqual(stat.S_IMODE((programs / name).stat().st_mode), 0o755, name)

        config = self.path("/etc/infraguard-domain-probe")
        domains = json.loads((config / "domains.json").read_text())
        self.assertEqual(domains["domains"], [{"domain": "vivekshyamm.com", "include_www": True,
                                               "marker": "Vivek Shyam"}])
        self.assertEqual((config / "domain-probe.conf").read_text(),
                         "MASTER_URL=http://192.0.2.10:8080\nPROBE_ID=local-1\n"
                         "PRIVATE_KEY=/etc/infraguard-domain-probe/domain-probe.key\n")
        self.assertEqual(stat.S_IMODE((config / "domain-probe.key").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((config / "domains.json").stat().st_mode), 0o640)
        self.assertIn("BEGIN PUBLIC KEY", (config / "domain-probe.pub").read_text())

        cron = self.path("/etc/cron.d/infraguard-domain-probe")
        self.assertEqual(stat.S_IMODE(cron.stat().st_mode), 0o644)
        lines = cron.read_text().splitlines()
        self.assertIn("* * * * * infraguard-probe /usr/local/lib/infraguard-domain-probe/"
                      "domain-dispatch.sh run 2>&1 | logger -t infraguard-domain-probe", lines)
        self.assertIn("INFRAGUARD_DOMAIN_SUBMITTER=/usr/local/lib/infraguard-domain-probe/"
                      "domain-submit.py", lines)
        self.assertIn("INFRAGUARD_STATE_DIR=/var/lib/infraguard-domain-probe", lines)

        calls = self.calls()
        self.assertTrue(any(c.startswith("useradd --system") and c.endswith("infraguard-probe")
                            for c in calls))
        self.assertTrue(any("infraguard-probe:infraguard-probe" in c
                            and c.endswith("domain-probe.key") for c in calls))
        self.assertIn("domain-probes.sh add local-1 --public-key domain-probe.pub "
                      "--domain vivekshyamm.com", result.stdout)

    def test_rerun_keeps_configuration_and_key(self):
        self.assertEqual(self.install().returncode, 0)
        config = self.path("/etc/infraguard-domain-probe")
        domains = config / "domains.json"
        domains.write_text(domains.read_text().replace('"revision": 1', '"revision": 2'))
        key = (config / "domain-probe.key").read_bytes()
        result = self.run_installer("install", "--domain", "example.com")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("apply to a new domains.json only", result.stdout)
        self.assertEqual(json.loads(domains.read_text())["revision"], 2)
        self.assertEqual((config / "domain-probe.key").read_bytes(), key)
        self.assertEqual(sum(c.startswith("useradd") for c in self.calls()), 1)

    def test_invalid_existing_configuration_stops_install(self):
        self.assertEqual(self.install().returncode, 0)
        (self.path("/etc/infraguard-domain-probe") / "domains.json").write_text("{}")
        result = self.run_installer("install")
        self.assertEqual(result.returncode, 1)
        self.assertIn("domains.json is not valid", result.stderr)

    def test_rejected_options(self):
        cases = {
            "needs --master-url and --domain": ["install", "--domain", "vivekshyamm.com"],
            "--master-url must look like": ["install", "--master-url", "http://h/x",
                                            "--domain", "vivekshyamm.com"],
            "--domain must be a registered .com": ["install", "--master-url", "http://h:1",
                                                   "--domain", "example.org"],
            "--probe-id": ["install", "--master-url", "http://h:1", "--domain",
                           "vivekshyamm.com", "--probe-id", "Bad_ID"],
            "usage": ["reinstall"],
        }
        for expected, args in cases.items():
            with self.subTest(expected):
                result = self.run_installer(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn(expected, result.stderr)
        self.assertFalse(self.path("/etc/cron.d/infraguard-domain-probe").exists())

    def test_uninstall_keeps_data_unless_purged(self):
        self.assertEqual(self.install().returncode, 0)
        result = self.run_installer("uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.path("/etc/cron.d/infraguard-domain-probe").exists())
        self.assertFalse(self.path("/usr/local/lib/infraguard-domain-probe").exists())
        self.assertTrue(self.path("/etc/infraguard-domain-probe/domain-probe.key").exists())
        result = self.run_installer("uninstall", "--purge")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.path("/etc/infraguard-domain-probe").exists())
        self.assertFalse(self.path("/var/lib/infraguard-domain-probe").exists())
        self.assertIn("userdel infraguard-probe", self.calls())

    def test_installed_dispatcher_runs(self):
        self.assertEqual(self.install().returncode, 0)
        lib = self.path("/usr/local/lib/infraguard-domain-probe")
        result = subprocess.run(
            [str(lib / "domain-dispatch.sh"), "next", "--schedule", "0 9 * * *",
             "--timezone", "UTC", "--after", "2026-11-26T10:00Z", "--count", "1"],
            capture_output=True, text=True, timeout=60, check=False,
            env={**os.environ, "INFRAGUARD_CONFIG_DIR": str(self.path("/etc/infraguard-domain-probe"))})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["runs"][0]["slot"], "2026-11-27T09:00:00Z")


if __name__ == "__main__":
    unittest.main()
