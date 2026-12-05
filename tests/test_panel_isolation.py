"""Phase C: the panel's token-isolation startup check.

Three kinds of evidence, kept apart on purpose:
- Logic: errno, ACL and layout mapping with patched calls. These prove
  the decision logic only, never operating-system enforcement.
- Real EACCES without privileges: a 0000 file owned by the test user.
- Namespace: an unprivileged user namespace (unshare --map-auto) with its
  own mount namespace, a bind-mounted passwd/group, and setpriv to run the
  check under distinct uids, gids, supplementary groups and capabilities.
  The kernel enforces every access there. A staged availability check
  (tools, user namespace, id mapping, mount, setpriv, ownership/ACL) skips
  the class naming the first failing stage, its output and observed process
  facts. Once it passes, any driver or runner failure fails the test.
  Limits: tmpfs, no systemd, no SELinux/AppArmor, no real host accounts.
No test uses sudo or changes a host account, group or permission.
"""

import errno
import inspect
import json
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PANEL = ROOT / "master" / "panel"
sys.path.insert(0, str(PANEL))
sys.path.insert(0, str(ROOT / "master"))

import isolation  # noqa: E402

UNIT = ROOT / "packaging" / "panel" / "infraguard-panel.service"
DROPIN = ROOT / "packaging" / "panel" / "infraguard-alerts.service.d" / "notifications.conf"
ALERTS_UNIT = ROOT / "packaging" / "systemd" / "infraguard-alerts.service"


def acl(*tags):
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", t, 7, 0) for t in tags)


def oserror(number):
    return OSError(number, os.strerror(number))


class Probes(unittest.TestCase):
    """Logic of the open probes (patched os.open) and real open/close."""

    def test_token_errno_mapping(self):
        cases = {errno.EACCES: None, errno.ENOENT: ("token_missing", "/t"),
                 errno.EPERM: ("token_check_failed", "EPERM"),
                 errno.ELOOP: ("token_check_failed", "ELOOP"),
                 errno.ENOTDIR: ("token_check_failed", "ENOTDIR"),
                 errno.EIO: ("token_check_failed", "EIO")}
        for number, expected in cases.items():
            with mock.patch.object(isolation.os, "open", side_effect=oserror(number)):
                self.assertEqual(isolation.check_token("/t"), expected, number)

    def test_secondary_accepts_only_eacces_and_enoent(self):
        for number in (errno.EACCES, errno.ENOENT):
            with mock.patch.object(isolation.os, "open", side_effect=oserror(number)):
                self.assertIsNone(isolation.check_secondary("alerts", "/a"))
        with mock.patch.object(isolation.os, "open", side_effect=oserror(errno.EPERM)):
            self.assertEqual(isolation.check_secondary("status", "/s"),
                             ("status_check_failed", "EPERM"))

    def test_open_success_fails_closes_and_never_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp, "alerting.conf")
            token.write_text("ALERT_TELEGRAM_TOKEN=secret\n")
            before = set(os.listdir("/proc/self/fd"))
            with mock.patch.object(isolation.os, "read", side_effect=AssertionError("read")):
                self.assertEqual(isolation.check_token(str(token)), ("token_readable", str(token)))
                self.assertEqual(isolation.check_secondary("alerts", str(token)),
                                 ("alerts_accessible", str(token)))
            self.assertEqual(set(os.listdir("/proc/self/fd")), before)

    def test_probe_flags_are_nonblocking_readonly(self):
        flags = isolation.PROBE_FLAGS
        self.assertTrue(flags & os.O_NONBLOCK and flags & os.O_NOCTTY and flags & os.O_CLOEXEC)
        self.assertFalse(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))

    def test_fifo_does_not_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            fifo = os.path.join(tmp, "alerting.conf")
            os.mkfifo(fifo, 0o600)
            self.assertEqual(isolation.check_token(fifo), ("token_readable", fifo))

    @unittest.skipIf(os.geteuid() == 0, "root bypasses DAC; real EACCES needs a non-root runner")
    def test_real_eacces_without_privileges(self):
        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp, "alerting.conf")
            token.write_text("x")
            token.chmod(0)
            self.assertIsNone(isolation.check_token(str(token)))
            closed = Path(tmp, "closed")
            closed.mkdir(mode=0)
            try:
                self.assertIsNone(isolation.check_token(str(closed / "alerting.conf")))
                self.assertIsNone(isolation.check_secondary("status", str(closed / "x.json")))
            finally:
                closed.chmod(0o700)


class Identity(unittest.TestCase):
    def setUp(self):
        self.account = mock.Mock(pw_name="infraguard-panel", pw_uid=1001, pw_gid=1001)
        self.master = mock.Mock(gr_gid=1002, gr_mem=[])
        self.tmp = tempfile.TemporaryDirectory()
        self.status = Path(self.tmp.name, "status")
        self.status.write_text("Name:\tx\nCapInh:\t0\nCapPrm:\t0000000000000000\n"
                               "CapEff:\t0000000000000000\nCapAmb:\t0000000000000000\n")

    def tearDown(self):
        self.tmp.cleanup()

    def run_identity(self, uids=(1001,) * 3, gids=(1001,) * 3, groups=(1004,),
                     account=None, master=None):
        account, master = account or self.account, master or self.master
        with mock.patch.object(isolation.os, "getresuid", return_value=uids), \
             mock.patch.object(isolation.os, "getresgid", return_value=gids), \
             mock.patch.object(isolation.os, "getgroups", return_value=list(groups)), \
             mock.patch.object(isolation.pwd, "getpwuid",
                               side_effect=account if isinstance(account, Exception)
                               else lambda uid: account), \
             mock.patch.object(isolation.grp, "getgrnam",
                               side_effect=master if isinstance(master, Exception)
                               else lambda name: master):
            return isolation.identity(str(self.status))

    def code(self, **kwargs):
        result = self.run_identity(**kwargs)
        return result and result[0]

    def test_isolated_identity_passes(self):
        self.assertIsNone(self.run_identity())

    def test_root_in_any_uid_slot(self):
        for uids in ((0, 1001, 1001), (1001, 0, 1001), (1001, 1001, 0)):
            self.assertEqual(self.code(uids=uids), "root_identity")

    def test_account_must_be_exact_and_consistent(self):
        other = mock.Mock(pw_name="infraguard-panel2", pw_uid=1001, pw_gid=1001)
        self.assertEqual(self.code(account=other), "wrong_account")
        self.assertEqual(self.code(uids=(1001, 1001, 1005)), "wrong_account")
        self.assertEqual(self.code(account=KeyError("uid")), "identity_unresolved")

    def test_master_group_in_any_position(self):
        self.assertEqual(self.code(gids=(1002, 1001, 1001)), "master_group_member")
        self.assertEqual(self.code(gids=(1001, 1001, 1002)), "master_group_member")
        self.assertEqual(self.code(groups=(1004, 1002)), "master_group_member")
        primary = mock.Mock(pw_name="infraguard-panel", pw_uid=1001, pw_gid=1002)
        self.assertEqual(self.code(account=primary), "master_group_member")
        listed = mock.Mock(gr_gid=1002, gr_mem=["infraguard-panel"])
        self.assertEqual(self.code(master=listed), "master_group_member")
        self.assertEqual(self.code(master=KeyError("group")), "identity_unresolved")

    def test_capabilities(self):
        clean = self.status.read_text()
        for key in ("CapEff", "CapPrm", "CapAmb"):
            self.status.write_text(clean.replace(f"{key}:\t0000000000000000",
                                                 f"{key}:\t0000000000000004"))
            self.assertEqual(self.code(), "capabilities_present", key)
        for text in ("CapEff:\t0\nCapPrm:\t0\n", "CapEff:\tzz\nCapPrm:\t0\nCapAmb:\t0\n", ""):
            self.status.write_text(text)
            self.assertEqual(self.code(), "capabilities_unresolved", text)
        self.status.unlink()
        self.assertEqual(self.code(), "capabilities_unresolved")

    def test_real_process_capabilities_are_read(self):
        result = isolation.capabilities()
        self.assertIn(result, (None, ("capabilities_present", "effective/permitted/ambient")))
        if os.geteuid() != 0:
            self.assertIsNone(result)


class Acl(unittest.TestCase):
    def check(self, access=None, default=None, path="/p", optional=False):
        def getxattr(target, name):
            value = access if name == isolation.ACL_ACCESS else default
            if isinstance(value, Exception):
                raise value
            if value is None:
                raise oserror(errno.ENODATA)
            return value
        with mock.patch.object(isolation.os, "getxattr", side_effect=getxattr):
            return isolation.check_acl(path, optional)

    def test_mapping(self):
        self.assertIsNone(self.check())
        self.assertIsNone(self.check(access=acl(0x01, 0x04, 0x20)))
        self.assertEqual(self.check(access=acl(0x01, 0x02, 0x04, 0x10, 0x20))[0], "acl_extended")
        self.assertEqual(self.check(access=acl(0x01, 0x04, 0x08, 0x10, 0x20))[0], "acl_extended")
        self.assertEqual(self.check(default=acl(0x01, 0x04, 0x20))[0], "acl_default")
        self.assertEqual(self.check(access=b"\x02\x00\x00\x00\x01")[0], "acl_inconclusive")
        self.assertEqual(self.check(access=struct.pack("<I", 1))[0], "acl_inconclusive")
        for number in (errno.EOPNOTSUPP, errno.ENOTSUP):
            self.assertEqual(self.check(access=oserror(number))[0], "acl_unsupported")
        for number in (errno.EACCES, errno.EIO, errno.ENOENT):
            self.assertEqual(self.check(access=oserror(number))[0], "acl_inconclusive")
        self.assertIsNone(self.check(access=oserror(errno.ENOENT), optional=True))

    def test_production_acl_paths_cover_parents(self):
        paths = dict(isolation.PRODUCTION.acl_paths)
        for path in ("/", "/etc", "/etc/infraguard-master", "/var", "/var/lib",
                     "/etc/infraguard-panel", "/var/lib/infraguard-panel",
                     "/var/lib/infraguard-panel/domain-setup/notifications"):
            self.assertIn(path, paths)
            self.assertFalse(paths[path], path)
        self.assertTrue(paths["/var/lib/infraguard-master"])

    def test_real_filesystem_inspection(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = isolation.check_acl(tmp)
        if result and result[0] == "acl_unsupported":
            self.skipTest("temporary filesystem has no POSIX ACL support")
        self.assertIsNone(result)


class Layout(unittest.TestCase):
    """Layout logic against a tree owned by the test user (names patched)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.where = isolation.layout(os.path.join(self.tmp.name, "etc"),
                                      os.path.join(self.tmp.name, "var"))
        self.entries = {e.name: e for e in self.where.entries}
        for entry in self.where.entries:
            if entry.kind == "dir":
                os.makedirs(entry.path, exist_ok=True)
        for entry in self.where.entries:
            if entry.kind == "file":
                Path(entry.path).write_text("{}")
            os.chmod(entry.path, entry.mode)
        uid, gid = os.geteuid(), os.getegid()
        self.ids = mock.patch.object(isolation, "_ids", return_value=(
            {isolation.PANEL_USER: uid, "root": uid},
            {isolation.PANEL_GROUP: gid, isolation.NOTIFY_GROUP: gid,
             isolation.DOMAIN_READ_GROUP: gid}))
        self.ids.start()

    def tearDown(self):
        self.ids.stop()
        for entry in self.where.entries:
            if os.path.isdir(entry.path) and not os.path.islink(entry.path):
                os.chmod(entry.path, 0o700)
        self.tmp.cleanup()

    def result(self):
        return isolation.check_layout(self.where.entries)

    def test_provisioned_layout_passes(self):
        self.assertIsNone(self.result())

    def test_optional_files_may_be_absent(self):
        for name in ("preferences", "setup_lock", "setup_journal", "notifications_lock",
                     "notifications_journal"):
            os.unlink(self.entries[name].path)
        self.assertIsNone(self.result())

    def test_required_directory_missing(self):
        for name in ("preferences", "notifications_lock", "notifications_journal"):
            os.unlink(self.entries[name].path)
        os.rmdir(self.entries["notifications"].path)
        self.assertEqual(self.result(), ("layout_missing", "notifications"))

    def test_mode_type_link_and_hardlink_refused(self):
        os.chmod(self.entries["notifications"].path, 0o750)
        self.assertEqual(self.result(), ("layout_invalid", "notifications"))
        os.chmod(self.entries["notifications"].path, 0o2750)
        os.chmod(self.entries["preferences"].path, 0o600)
        self.assertEqual(self.result(), ("layout_invalid", "preferences"))
        os.chmod(self.entries["preferences"].path, 0o640)
        os.chmod(self.entries["setup_lock"].path, 0o640)
        self.assertEqual(self.result(), ("layout_invalid", "setup_lock"))
        os.chmod(self.entries["setup_lock"].path, 0o400)
        self.assertIsNone(self.result())     # stricter private files are accepted
        journal = self.entries["setup_journal"].path
        os.link(journal, journal + ".copy")
        self.assertEqual(self.result(), ("layout_invalid", "setup_journal"))
        os.unlink(journal + ".copy")
        os.unlink(journal)
        os.symlink("/etc/hostname", journal)
        self.assertEqual(self.result(), ("layout_invalid", "setup_journal"))

    def test_domain_configuration_is_optional_but_exact_when_present(self):
        os.unlink(self.entries["domains_file"].path)
        self.assertIsNone(self.result())      # saved domains not written yet
        os.rmdir(self.entries["domains_dir"].path)
        self.assertIsNone(self.result())      # provisioned only with --with-panel
        os.mkdir(self.entries["domains_dir"].path)
        os.chmod(self.entries["domains_dir"].path, 0o750)
        self.assertEqual(self.result(), ("layout_invalid", "domains_dir"))   # setgid required
        os.chmod(self.entries["domains_dir"].path, 0o2750)
        domains = Path(self.entries["domains_file"].path)
        for mode, expected in ((0o644, None), (0o640, None),
                               (0o664, ("layout_invalid", "domains_file")),
                               (0o646, ("layout_invalid", "domains_file"))):
            domains.write_text("{}")
            os.chmod(domains, mode)
            self.assertEqual(self.result(), expected, oct(mode))

    def test_domain_read_group_needed_only_when_its_entries_exist(self):
        uid, gid = os.geteuid(), os.getegid()
        without = ({isolation.PANEL_USER: uid, "root": uid},
                   {isolation.PANEL_GROUP: gid, isolation.NOTIFY_GROUP: gid})
        with mock.patch.object(isolation, "_ids", return_value=without):
            self.assertEqual(self.result(), ("identity_unresolved", "domains_dir owner or group lookup"))
            os.unlink(self.entries["domains_file"].path)
            os.rmdir(self.entries["domains_dir"].path)
            self.assertIsNone(self.result())

    def test_owner_and_group_compared(self):
        with mock.patch.object(isolation, "_ids", return_value=(
                {isolation.PANEL_USER: os.geteuid(), "root": os.geteuid() + 1},
                {isolation.PANEL_GROUP: os.getegid(), isolation.NOTIFY_GROUP: os.getegid()})):
            self.assertEqual(self.result(), ("layout_invalid", "panel_config"))
        with mock.patch.object(isolation, "_ids", return_value=None):
            self.assertEqual(self.result()[0], "identity_unresolved")


class Order(unittest.TestCase):
    def test_first_failure_wins_and_later_checks_do_not_run(self):
        where = isolation.layout("/nonexistent-etc", "/nonexistent-var")
        with mock.patch.object(isolation, "identity", return_value=("wrong_account", "x")), \
             mock.patch.object(isolation.os, "open", side_effect=AssertionError("probed")):
            self.assertEqual(isolation.check(where), ("wrong_account", "x"))
        calls = []

        def fake_open(path, flags):
            calls.append(path)
            raise oserror(errno.ENOENT)
        with mock.patch.object(isolation, "identity", return_value=None), \
             mock.patch.object(isolation.os, "open", side_effect=fake_open), \
             mock.patch.object(isolation, "check_layout", side_effect=AssertionError("layout")):
            self.assertEqual(isolation.check(where)[0], "token_missing")
        self.assertEqual(calls, [where.token])
        with mock.patch.object(isolation, "identity", return_value=None), \
             mock.patch.object(isolation.os, "open",
                               side_effect=[oserror(errno.EACCES), 5, oserror(errno.EACCES)]), \
             mock.patch.object(isolation.os, "close"), \
             mock.patch.object(isolation, "check_layout", side_effect=AssertionError("layout")):
            self.assertEqual(isolation.check(where), ("alerts_accessible", where.alerts))
        with mock.patch.object(isolation, "identity", return_value=None), \
             mock.patch.object(isolation.os, "open", side_effect=oserror(errno.EACCES)), \
             mock.patch.object(isolation, "check_layout", return_value=("layout_missing", "setup")), \
             mock.patch.object(isolation, "check_acl", side_effect=AssertionError("acl")):
            self.assertEqual(isolation.check(where), ("layout_missing", "setup"))
        with mock.patch.object(isolation, "identity", return_value=None), \
             mock.patch.object(isolation.os, "open", side_effect=oserror(errno.EACCES)), \
             mock.patch.object(isolation, "check_layout", return_value=None), \
             mock.patch.object(isolation, "check_acl", return_value=None):
            self.assertIsNone(isolation.check(where))


class ConfigConsistency(unittest.TestCase):
    """panel.json must name the verified layout (GAPS: path mismatch)."""

    GOOD = {"domain_config": "/etc/infraguard-domains/domains.json",
            "domain_state_dir": "/var/lib/infraguard-panel/domain-setup"}

    def test_fixed_paths_pass(self):
        self.assertIsNone(isolation.check_config(dict(self.GOOD, origin="https://x")))
        self.assertEqual((isolation.PRODUCTION.domain_config, isolation.PRODUCTION.domain_state),
                         tuple(self.GOOD.values()))

    def test_mismatch_or_saving_disabled_refused(self):
        for key, value in (("domain_config", "/etc/infraguard/domains.json"),
                           ("domain_config", None),
                           ("domain_state_dir", "/var/lib/infraguard-master/domain-setup"),
                           ("domain_state_dir", None),
                           ("domain_state_dir", "/var/lib/infraguard-panel/domain-setup/")):
            with self.subTest(key=key, value=value):
                config = dict(self.GOOD)
                config[key] = value
                self.assertEqual(isolation.check_config(config), ("config_mismatch", key))

    def test_enforce_config_exits_2_without_echoing_values(self):
        with mock.patch.object(isolation.sys, "stderr") as stderr:
            with self.assertRaises(SystemExit) as raised:
                isolation.enforce_config(dict(self.GOOD, domain_config="/secret/elsewhere.json"))
        self.assertEqual(raised.exception.code, 2)
        written = "".join(c.args[0] for c in stderr.write.call_args_list)
        self.assertIn("config_mismatch (domain_config)", written)
        self.assertNotIn("/secret", written)
        isolation.enforce_config(dict(self.GOOD))   # no exit


class NoBypass(unittest.TestCase):
    def test_enforce_takes_nothing_and_uses_production(self):
        self.assertEqual(list(inspect.signature(isolation.enforce).parameters), [])
        self.assertEqual(isolation.PRODUCTION.token, "/etc/infraguard-master/alerting.conf")
        self.assertEqual(isolation.PRODUCTION.status,
                         "/var/lib/infraguard-master/alerts/channel-status.json")
        with mock.patch.object(isolation, "check", return_value=("token_readable", "t")) as check, \
             mock.patch.object(isolation.sys, "stderr") as stderr:
            with self.assertRaises(SystemExit) as raised:
                isolation.enforce()
        self.assertEqual(raised.exception.code, 2)
        check.assert_called_once_with()
        self.assertIn("token_readable", "".join(c.args[0] for c in stderr.write.call_args_list))

    def test_source_has_no_override_or_read(self):
        text = (PANEL / "isolation.py").read_text()
        for name in ("os.environ", "getenv", "sys.argv", "os.read(", "argparse", "fstat"):
            self.assertNotIn(name, text)

    def test_app_enforces_before_reading_configuration(self):
        text = (PANEL / "app.py").read_text()
        self.assertEqual(text.count("isolation.enforce()"), 1)
        main = text[text.index("def main("):]
        self.assertLess(main.index("isolation.enforce()"), main.index("load_config(args.config)"))
        # The configured paths are checked right after reading, before bind.
        self.assertEqual(text.count("isolation.enforce_config(config)"), 1)
        self.assertLess(main.index("load_config(args.config)"), main.index("isolation.enforce_config(config)"))
        self.assertLess(main.index("isolation.enforce_config(config)"), main.index("build_server("))
        self.assertLess(main.index('args.command == "hash-password"'),
                        main.index("isolation.enforce()"))
        for name in ("channel-status", "alerting.conf", "alerts/"):
            self.assertNotIn(name, text)

    def test_serve_exits_2_on_this_host_before_config(self):
        """The real production check, unpatched, under the test runner's
        own identity: it is not infraguard-panel, so serve must stop."""
        for argv in (["app.py", "serve", "--config", "/nonexistent/panel.json"],
                     ["isolation.py"]):
            run = subprocess.run([sys.executable, "-I", str(PANEL / argv[0]), *argv[1:]],
                                 capture_output=True, text=True, timeout=30,
                                 stdin=subprocess.DEVNULL)
            self.assertEqual(run.returncode, 2, run)
            output = run.stdout + run.stderr
            self.assertIn("isolation check failed:", output)
            self.assertNotIn("panel.json", output)


class Templates(unittest.TestCase):
    def directives(self, path):
        pairs = []
        for line in path.read_text().splitlines():
            if line and not line.startswith(("#", "[")) and "=" in line:
                key, _, value = line.partition("=")
                pairs.append((key, value))
        return pairs

    def test_panel_unit(self):
        pairs = self.directives(UNIT)
        values = dict(pairs)
        self.assertEqual((values["User"], values["Group"], values["SupplementaryGroups"]),
                         ("infraguard-panel", "infraguard-panel", "infraguard-operator"))
        self.assertNotIn("infraguard-master", " ".join(v for k, v in pairs if "Group" in k))
        for key, value in {"NoNewPrivileges": "yes", "CapabilityBoundingSet": "",
                           "AmbientCapabilities": "", "ProtectSystem": "strict",
                           "RestartPreventExitStatus": "2", "PrivateTmp": "yes",
                           "ProtectHome": "yes", "RestrictSUIDSGID": "yes",
                           "UMask": "0027"}.items():
            self.assertEqual(values[key], value, key)
        inaccessible = [v for k, v in pairs if k == "InaccessiblePaths"]
        self.assertEqual(inaccessible, ["-/etc/infraguard-master", "-/var/lib/infraguard-master"])
        writable = [v for k, v in pairs if k == "ReadWritePaths"]
        self.assertTrue(all("infraguard-master" not in v for v in writable))
        self.assertIn("app.py serve --config /etc/infraguard-panel/", values["ExecStart"])
        self.assertNotIn("Environment=INFRAGUARD", UNIT.read_text())

    def test_alerts_dropin(self):
        values = dict(self.directives(DROPIN))
        self.assertEqual(values["SupplementaryGroups"], "infraguard-notify-read")
        self.assertEqual(values["Environment"], "INFRAGUARD_DOMAIN_NOTIFICATIONS_DIR="
                         "/var/lib/infraguard-panel/domain-setup/notifications")
        self.assertEqual(values["ReadOnlyPaths"], "-/var/lib/infraguard-panel")

    def test_templates_and_panel_are_packaged(self):
        """Inverted from Phase C ("not packaged"): Master 0.4.9 packages the
        panel, its check and both templates (installed only with --with-panel)."""
        lines = (ROOT / "packaging" / "manifests" / "master.files").read_text().splitlines()
        for line in ("master/panel/isolation.py", "master/panel/app.py", "master/panel_gateway.py",
                     "installer/panel_setup.sh",
                     "packaging/panel/infraguard-panel.service -> systemd/infraguard-panel.service",
                     "packaging/panel/infraguard-alerts.service.d/notifications.conf -> "
                     "systemd/infraguard-alerts.service.d/notifications.conf"):
            self.assertIn(line, lines)
        for static in sorted((PANEL / "static").iterdir()):
            self.assertIn(f"master/panel/static/{static.name}", lines)

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze not installed")
    def test_systemd_analyze_verify_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(UNIT, tmp)
            shutil.copy(ALERTS_UNIT, tmp)
            os.mkdir(os.path.join(tmp, "infraguard-alerts.service.d"))
            shutil.copy(DROPIN, os.path.join(tmp, "infraguard-alerts.service.d"))
            for name in (UNIT.name, ALERTS_UNIT.name):
                run = subprocess.run(["systemd-analyze", "verify", "--man=no",
                                      os.path.join(tmp, name)],
                                     capture_output=True, text=True, timeout=60)
                self.assertEqual((run.returncode, run.stdout + run.stderr), (0, ""), name)


# ----------------------------------------------------------------------
# Real kernel enforcement in an unprivileged user namespace
# ----------------------------------------------------------------------

PANEL_ID, MASTER_ID, NOTIFY_ID, OPERATOR_ID, OUTSIDER_ID = 1001, 1002, 1003, 1004, 1005

PASSWD = (f"root:x:0:0::/root:/bin/sh\n"
          f"infraguard-panel:x:{PANEL_ID}:{PANEL_ID}::/nonexistent:/usr/sbin/nologin\n"
          f"infraguard-master:x:{MASTER_ID}:{MASTER_ID}::/nonexistent:/usr/sbin/nologin\n"
          f"outsider:x:{OUTSIDER_ID}:{OUTSIDER_ID}::/nonexistent:/usr/sbin/nologin\n")
GROUP = (f"root:x:0:\ninfraguard-panel:x:{PANEL_ID}:\ninfraguard-master:x:{MASTER_ID}:\n"
         f"infraguard-notify-read:x:{NOTIFY_ID}:\ninfraguard-operator:x:{OPERATOR_ID}:\n"
         f"outsider:x:{OUTSIDER_ID}:\n")

# Run by the namespace's root. It builds one tree per scenario and runs
# the check (or the access probes) under setpriv. Prints one JSON object.
# How one runner result is classified. Embedded verbatim in DRIVER and
# exec'd by the Classification tests, so both use the same code.
CLASSIFY = r'''
import json, re

# The only skippable result: this setpriv build has no ambient or
# inheritable capability option (getopt's own message, exit 1). Every other
# setpriv failure (EPERM applying capabilities, an unknown capability,
# setresuid/setgroups) is a defect and fails, and so does any stdout next to
# the getopt message. Output is never truncated and stdout is never hidden.
AMBIENT_UNAVAILABLE = re.compile(
    r"setpriv: unrecognized option '--(?:ambient|inh)-caps'"
    r"(?:\nTry 'setpriv --help' for more information\.)?")

def classify(returncode, stdout, stderr, optional=False):
    if returncode not in (0, 2):
        detail = "\n".join(part.strip() for part in (stderr, stdout) if part.strip())
        if (optional and returncode == 1 and stdout == ""
                and AMBIENT_UNAVAILABLE.fullmatch(stderr.strip())):
            return {"unavailable": detail}
        return {"error": f"exit {returncode}: {detail}"}
    if stdout.strip().startswith(("{", "[", "null")):
        return json.loads(stdout)
    return {"exit": returncode, "output": (stdout + stderr).strip()}
'''

DRIVER = CLASSIFY + r'''
import json, os, shutil, subprocess, sys
base, lib = sys.argv[1], sys.argv[2]
P, M, N, O, X = 1001, 1002, 1003, 1004, 1005
results = {}

def run(argv, optional=False):
    r = subprocess.run(argv, capture_output=True, text=True, cwd=base, timeout=60)
    return classify(r.returncode, r.stdout, r.stderr, optional)

def as_id(uid, groups, *rest, caps=None):
    cmd = ["setpriv", f"--reuid={uid}", f"--regid={uid}"]
    cmd += [f"--groups={','.join(map(str, groups))}"] if groups else ["--clear-groups"]
    if caps:
        cmd += [f"--inh-caps=+{caps}", f"--ambient-caps=+{caps}"]
    return cmd + ["python3", "-I", os.path.join(lib, "runner.py"), *rest]

def mk(path, uid, gid, mode, kind="dir", data="{}"):
    if kind == "dir":
        os.mkdir(path)
    else:
        with open(path, "w") as f:
            f.write(data)
    os.chown(path, uid, gid)
    os.chmod(path, mode)

def tree(name):
    root = os.path.join(base, name); os.mkdir(root); os.chmod(root, 0o755)
    etc, var = os.path.join(root, "etc"), os.path.join(root, "var")
    for d in (etc, var):
        mk(d, 0, 0, 0o755)
    mk(f"{etc}/infraguard-master", M, M, 0o750)
    mk(f"{etc}/infraguard-master/alerting.conf", 0, M, 0o640, "file",
       "ALERT_TELEGRAM_TOKEN=123456:SECRET\n")
    mk(f"{etc}/infraguard-panel", 0, P, 0o750)
    mk(f"{etc}/infraguard-panel/credentials.json", 0, P, 0o640, "file")
    mk(f"{var}/infraguard-master", M, M, 0o750)
    mk(f"{var}/infraguard-master/alerts", M, M, 0o750)
    mk(f"{var}/infraguard-master/alerts/channel-status.json", M, M, 0o640, "file")
    s = f"{var}/infraguard-panel/domain-setup"
    mk(f"{var}/infraguard-panel", P, N, 0o710)
    mk(s, P, N, 0o710)
    mk(f"{s}/domain-setup.lock", P, P, 0o600, "file", "")
    mk(f"{s}/domain-setup-audit.jsonl", P, P, 0o640, "file", "")
    mk(f"{s}/notifications", P, N, 0o2750)
    mk(f"{s}/notifications/domain-notifications.json", P, N, 0o640, "file")
    return etc, var

def check(name, mutate=None, uid=P, groups=(O,), caps=None, prefix=()):
    etc, var = tree(name)
    if mutate:
        try:
            mutate(etc, var)
        except (OSError, subprocess.CalledProcessError) as error:
            results[name] = {"error": f"setup failed: {error!r}"}
            return
    argv = list(prefix) + (as_id(uid, groups, "check", etc, var, caps=caps) if uid is not None
                           else ["python3", "-I", os.path.join(lib, "runner.py"), "check", etc, var])
    results[name] = run(argv, optional=caps is not None)

def sh(*argv):
    subprocess.run(argv, check=True, capture_output=True)

def token_open(etc, var):
    os.chmod(f"{etc}/infraguard-master", 0o755); os.chmod(f"{etc}/infraguard-master/alerting.conf", 0o644)

def token_acl(etc, var):
    sh("setfacl", "-m", f"u:{P}:x", f"{etc}/infraguard-master")
    sh("setfacl", "-m", f"u:{P}:r", f"{etc}/infraguard-master/alerting.conf")

def token_gone(etc, var):
    os.chmod(f"{etc}/infraguard-master", 0o755); os.unlink(f"{etc}/infraguard-master/alerting.conf")

def token_link(target):
    def mutate(etc, var):
        os.chmod(f"{etc}/infraguard-master", 0o755)
        t = f"{etc}/infraguard-master/alerting.conf"; os.unlink(t)
        if target == "loop":
            os.symlink(t, t)
        elif target == "readable":
            mk(f"{etc}/elsewhere.conf", 0, 0, 0o644, "file", "x"); os.symlink(f"{etc}/elsewhere.conf", t)
        else:
            os.symlink(f"{etc}/missing.conf", t)
    return mutate

def token_fifo(etc, var):
    os.chmod(f"{etc}/infraguard-master", 0o755)
    t = f"{etc}/infraguard-master/alerting.conf"; os.unlink(t); os.mkfifo(t, 0o644)

def alerts_open(etc, var):
    os.chmod(f"{var}/infraguard-master", 0o755); os.chmod(f"{var}/infraguard-master/alerts", 0o755)

def status_open(etc, var):
    os.chmod(f"{var}/infraguard-master", 0o711); os.chmod(f"{var}/infraguard-master/alerts", 0o711)
    os.chmod(f"{var}/infraguard-master/alerts/channel-status.json", 0o644)

def state_moved(etc, var):
    shutil.rmtree(f"{var}/infraguard-master")

def default_acl(etc, var):
    sh("setfacl", "-d", "-m", f"u:{P}:r", f"{etc}/infraguard-master")

def extended_acl(etc, var):
    sh("setfacl", "-m", f"u:{X}:r", f"{var}/infraguard-panel/domain-setup/notifications")

def parent_acl(etc, var):
    sh("setfacl", "-m", f"u:{X}:x", var)

def no_setgid(etc, var):
    os.chmod(f"{var}/infraguard-panel/domain-setup/notifications", 0o750)

def prefs_group(etc, var):
    os.chown(f"{var}/infraguard-panel/domain-setup/notifications/domain-notifications.json", P, P)

def journal_shared(etc, var):
    os.chown(f"{var}/infraguard-panel/domain-setup/domain-setup-audit.jsonl", P, N)

def notes_gone(etc, var):
    shutil.rmtree(f"{var}/infraguard-panel/domain-setup/notifications")

def state_link(etc, var):
    os.rename(f"{var}/infraguard-panel", f"{var}/real-panel")
    os.symlink(f"{var}/real-panel", f"{var}/infraguard-panel")

check("isolated")
check("isolated_no_groups", groups=())
check("master_supplementary", groups=(O, M))
check("ns_root", uid=None)
check("outsider", uid=X, groups=())
check("ambient_caps", caps="dac_read_search")
check("token_mode_open", token_open)
check("token_acl_grant", token_acl)
check("token_missing", token_gone)
check("token_dangling_link", token_link("dangling"))
check("token_link_readable", token_link("readable"))
check("token_link_loop", token_link("loop"))
check("token_fifo", token_fifo)
check("alerts_open", alerts_open)
check("status_open", status_open)
check("state_moved", state_moved)
check("default_acl_master_conf", default_acl)
check("extended_acl_notifications", extended_acl)
check("extended_acl_parent", parent_acl)
check("notifications_no_setgid", no_setgid)
check("preferences_wrong_group", prefs_group)
check("setup_journal_shared", journal_shared)
check("notifications_missing", notes_gone)
check("panel_state_symlink", state_link)

etc, var = tree("access")
results["access"] = {
    "panel": run(as_id(P, (O,), "access", etc, var)),
    "alerts": run(as_id(M, (N,), "access", etc, var)),
    "operator_api": run(as_id(M, (O,), "access", etc, var)),
    "outsider": run(as_id(X, (), "access", etc, var)),
}
results["production"] = run(as_id(P, (O,), "production"))
print(json.dumps(results))
'''

RUNNER = r'''
import errno, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolation

def attempt(action):
    try:
        action()
        return "ok"
    except OSError as error:
        return errno.errorcode.get(error.errno, str(error.errno))

def read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    os.close(fd)

def create(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
    os.close(fd)
    os.unlink(path)

mode = sys.argv[1]
if mode == "check":
    print(json.dumps(isolation.check(isolation.layout(sys.argv[2], sys.argv[3]))))
elif mode == "production":
    failure = isolation.check()
    print(json.dumps({"failure": failure}))
else:
    etc, var = sys.argv[2], sys.argv[3]
    setup = f"{var}/infraguard-panel/domain-setup"
    notes = f"{setup}/notifications"
    with open("/proc/self/status") as f:
        caps = {k: v.strip() for k, _, v in (l.partition(":") for l in f) if k.startswith("Cap")}
    created_group = None
    try:
        fd = os.open(f"{notes}/probe", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
        created_group = os.fstat(fd).st_gid
        os.close(fd)
        os.unlink(f"{notes}/probe")
    except OSError:
        pass
    print(json.dumps({
        "uid": os.getresuid(), "gid": os.getresgid(), "groups": sorted(os.getgroups()),
        "CapEff": caps.get("CapEff"), "CapPrm": caps.get("CapPrm"),
        "token": attempt(lambda: read(f"{etc}/infraguard-master/alerting.conf")),
        "status": attempt(lambda: read(f"{var}/infraguard-master/alerts/channel-status.json")),
        "credentials": attempt(lambda: read(f"{etc}/infraguard-panel/credentials.json")),
        "preferences": attempt(lambda: read(f"{notes}/domain-notifications.json")),
        "list_notifications": attempt(lambda: os.listdir(notes)),
        "create_in_notifications": attempt(lambda: create(f"{notes}/probe2")),
        "created_group": created_group,
        "setup_journal": attempt(lambda: read(f"{setup}/domain-setup-audit.jsonl")),
        "append_setup_journal": attempt(lambda: os.close(os.open(
            f"{setup}/domain-setup-audit.jsonl", os.O_WRONLY | os.O_APPEND))),
    }))
'''


NAMESPACE_TOOLS = ("unshare", "setpriv", "newuidmap", "newgidmap", "setfacl", "mount")
UNSHARE = ["unshare", "--map-auto", "--map-root-user"]

# Stage 5, run as the namespace's root: the operations the driver needs.
# Each prints which operation failed, so the skip names it.
CAPABILITY_SCRIPT = r"""
set -u
d=$(mktemp -d) || { echo "mktemp failed"; exit 1; }
trap 'rm -rf "$d"' EXIT
step() { name=$1; shift; out=$("$@" 2>&1) || { echo "$name failed: $out"; exit 1; }; }
step "chown to mapped ids" chown 1002:1003 "$d"
step "setgid chmod" chmod 2750 "$d"
step "file create" touch "$d/f"
step "chown file" chown 1001:1003 "$d/f"
step "setfacl access ACL" setfacl -m u:1001:r "$d/f"
step "setfacl default ACL" setfacl -d -m u:1001:r "$d"
step "mkfifo" mkfifo "$d/p"
"""


def observed_context():
    """Facts about this process, reported with a skip. No cause is inferred."""
    facts = []
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("NoNewPrivs:"):
                facts.append("NoNewPrivs=" + line.split(":", 1)[1].strip())
    except OSError:
        facts.append("NoNewPrivs=unknown")
    try:
        facts.append("lsm label=" + Path("/proc/self/attr/current").read_text().strip())
    except OSError:
        facts.append("lsm label=unknown")
    for name in ("kernel/apparmor_restrict_unprivileged_userns",
                 "kernel/unprivileged_userns_clone", "user/max_user_namespaces"):
        try:
            facts.append(f"{name.split('/')[-1]}={Path('/proc/sys', name).read_text().strip()}")
        except OSError:
            pass
    return "observed: " + ", ".join(facts)


def _stage(argv, timeout=30):
    """(ok, output). A tool that cannot start counts as a failure."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, repr(error)
    output = (r.stdout + r.stderr).strip()
    return r.returncode == 0, output


def _mapped(output):
    """Total ids in a uid_map/gid_map dump."""
    total = 0
    for line in output.splitlines():
        fields = line.split()
        if len(fields) == 3 and all(f.isdigit() for f in fields):
            total += int(fields[2])
    return total


def namespace_unavailable():
    """None when every stage the driver needs works, else the first failing
    stage and its exact output, plus observed process facts."""
    missing = [tool for tool in NAMESPACE_TOOLS if not shutil.which(tool)]
    if missing:
        return f"stage tools: missing {', '.join(missing)} ({observed_context()})"
    stages = (
        ("user namespace", ["unshare", "--user", "--map-root-user", "true"], None),
        ("subordinate id mapping", UNSHARE + ["sh", "-c", "cat /proc/self/uid_map; echo --;"
                                              " cat /proc/self/gid_map"], "mapping"),
        ("mount namespace", UNSHARE + ["--mount", "sh", "-c",
                                       "mount --bind /etc/passwd /etc/passwd"], None),
        ("setpriv identity switch", UNSHARE + ["setpriv", "--reuid=1001", "--regid=1001",
                                               "--groups=1004", "id", "-u"], "1001"),
        ("ownership and ACL operations", UNSHARE + ["sh", "-c", CAPABILITY_SCRIPT], None),
    )
    for name, argv, expect in stages:
        ok, output = _stage(argv)
        if ok and expect == "mapping":
            uid_map, _, gid_map = output.partition("--")
            if min(_mapped(uid_map), _mapped(gid_map)) <= OUTSIDER_ID:
                ok, output = False, "fewer ids mapped than the scenarios need: " + output
        elif ok and expect is not None and output != expect:
            ok, output = False, f"expected {expect!r}, got {output!r}"
        if not ok:
            return f"stage {name}: {output or 'no output'} ({observed_context()})"
    return None


class AvailabilityStages(unittest.TestCase):
    """Harness logic only: which stage a failure is reported as. Command
    output is simulated here; no permission or kernel result is."""

    MAPS = "0 1000 1\n1 100000 65535\n--\n0 1000 1\n1 100000 65535"

    def reason(self, failing=None, output="boom", mapping=MAPS, uid="1001"):
        names = ["user namespace", "subordinate id mapping", "mount namespace",
                 "setpriv identity switch", "ownership and ACL operations"]
        answers = iter([(True, ""), (True, mapping), (True, ""), (True, uid), (True, "")])

        def stage(argv, timeout=30):
            index = stage.calls
            stage.calls += 1
            ok, text = next(answers)
            return (False, output) if failing == names[index] else (ok, text)
        stage.calls = 0
        with mock.patch(f"{__name__}._stage", side_effect=stage), \
             mock.patch(f"{__name__}.shutil.which", return_value="/usr/bin/x"):
            return namespace_unavailable(), stage.calls

    def test_each_stage_is_named_and_stops_later_stages(self):
        for index, name in enumerate(["user namespace", "subordinate id mapping",
                                      "mount namespace", "setpriv identity switch",
                                      "ownership and ACL operations"]):
            reason, calls = self.reason(failing=name, output=f"{name} said no")
            self.assertTrue(reason.startswith(f"stage {name}: {name} said no ("), reason)
            self.assertIn("observed: NoNewPrivs=", reason)
            self.assertEqual(calls, index + 1)

    def test_all_stages_pass(self):
        self.assertEqual(self.reason(), (None, 5))

    def test_too_few_ids_and_wrong_switch_are_failures(self):
        reason, _ = self.reason(mapping="0 1000 1\n--\n0 1000 1")
        self.assertTrue(reason.startswith("stage subordinate id mapping: fewer ids"), reason)
        reason, _ = self.reason(uid="0")
        self.assertTrue(reason.startswith("stage setpriv identity switch: expected '1001'"),
                        reason)

    def test_driver_errors_fail_and_only_optional_features_skip(self):
        case = Namespace("test_layout")
        case.results = {"broken": {"error": "exit 1: Traceback"},
                        "ambient": {"unavailable": "setpriv: unrecognized option"}}
        with self.assertRaises(AssertionError):
            case.outcome("broken")
        with self.assertRaises(unittest.SkipTest):
            case.outcome("ambient")
        self.assertTrue(DRIVER.startswith(CLASSIFY))
        self.assertIn("return classify(r.returncode, r.stdout, r.stderr, optional)", DRIVER)
        self.assertIn('results[name] = {"error": f"setup failed: {error!r}"}', DRIVER)

    def test_long_output_is_kept_whole(self):
        long = "x" * 5000 + " END"
        with mock.patch(f"{__name__}.shutil.which", return_value="/x"), \
             mock.patch(f"{__name__}._stage", return_value=(False, long)):
            reason = namespace_unavailable()
        self.assertIn(long, reason)
        self.assertIn("observed: NoNewPrivs=", reason)

    def test_missing_tools_listed(self):
        with mock.patch(f"{__name__}.shutil.which",
                        side_effect=lambda tool: None if tool in ("newuidmap", "setfacl") else "/x"):
            reason = namespace_unavailable()
        self.assertTrue(reason.startswith("stage tools: missing newuidmap, setfacl (observed: "),
                        reason)
        self.assertIn("NoNewPrivs=", reason)


class Classification(unittest.TestCase):
    """The driver's classify(), exec'd from the same source it embeds.
    Messages are those util-linux setpriv 2.41 prints (observed here)."""

    def setUp(self):
        scope = {}
        exec(CLASSIFY, scope)
        self.classify = scope["classify"]

    def test_only_a_missing_ambient_option_may_skip(self):
        for option in ("--ambient-caps", "--inh-caps"):
            for tail in ("", "\nTry 'setpriv --help' for more information."):
                stderr = f"setpriv: unrecognized option '{option}'{tail}\n"
                self.assertEqual(self.classify(1, "", stderr, optional=True),
                                 {"unavailable": stderr.strip()})

    def test_other_setpriv_failures_fail_even_when_optional(self):
        for code, stderr in ((127, "setpriv: apply capabilities: Operation not permitted"),
                             (1, 'setpriv: unknown capability "nosuchcap"'),
                             (127, "setpriv: setresuid failed: Operation not permitted"),
                             (127, "setpriv: setgroups failed: Operation not permitted"),
                             (1, "setpriv: unrecognized option '--bogus'"),
                             (127, "setpriv: unrecognized option '--ambient-caps'"),
                             (1, "setpriv: unrecognized option '--ambient-caps'\nTraceback"),
                             (1, "Traceback (most recent call last):\n  boom")):
            self.assertEqual(self.classify(code, "", stderr, optional=True),
                             {"error": f"exit {code}: {stderr}"}, stderr)

    def test_extra_stdout_fails_and_is_reported(self):
        stderr = "setpriv: unrecognized option '--ambient-caps'\n"
        for stdout in ("uid=1001\n", " ", "\n", '{"unexpected": true}'):
            self.assertEqual(self.classify(1, stdout, stderr, optional=True),
                             {"error": "exit 1: " + "\n".join(
                                 p.strip() for p in (stderr, stdout) if p.strip())}, repr(stdout))
        self.assertEqual(self.classify(1, "uid=1001\n", stderr, optional=True),
                         {"error": "exit 1: setpriv: unrecognized option '--ambient-caps'"
                                   "\nuid=1001"})
        self.assertEqual(self.classify(5, "out", "err"), {"error": "exit 5: err\nout"})

    def test_not_optional_never_skips(self):
        stderr = "setpriv: unrecognized option '--ambient-caps'"
        self.assertEqual(self.classify(1, "", stderr), {"error": f"exit 1: {stderr}"})

    def test_results_and_output_are_complete(self):
        self.assertIsNone(self.classify(0, "null\n", ""))
        self.assertEqual(self.classify(2, '["token_readable", "/t"]', ""), ["token_readable", "/t"])
        long = "y" * 5000
        self.assertEqual(self.classify(3, "", long), {"error": f"exit 3: {long}"})
        self.assertEqual(self.classify(0, long, ""), {"exit": 0, "output": long})


class Namespace(unittest.TestCase):
    """Real kernel DAC and ACL enforcement under distinct identities."""

    @classmethod
    def setUpClass(cls):
        reason = namespace_unavailable()
        if reason:
            raise unittest.SkipTest(reason)
        cls.tmp = tempfile.mkdtemp(prefix="ig-isolation-")
        os.chmod(cls.tmp, 0o755)
        lib = os.path.join(cls.tmp, "lib")
        os.mkdir(lib)
        shutil.copy(PANEL / "isolation.py", lib)
        for name, text in (("runner.py", RUNNER), ("driver.py", DRIVER),
                           ("passwd", PASSWD), ("group", GROUP)):
            Path(lib, name).write_text(text)
        os.chmod(lib, 0o755)
        for name in os.listdir(lib):
            os.chmod(os.path.join(lib, name), 0o644)
        script = (f"mount --bind {lib}/passwd /etc/passwd && mount --bind {lib}/group /etc/group"
                  f" && exec python3 -I {lib}/driver.py {cls.tmp} {lib}")
        run = subprocess.run(["unshare", "--map-auto", "--map-root-user", "--mount",
                              "sh", "-c", script], capture_output=True, text=True, timeout=600)
        if run.returncode != 0:
            shutil.rmtree(cls.tmp, ignore_errors=True)
            raise AssertionError(f"namespace driver failed (exit {run.returncode}): "
                                 f"{run.stderr or run.stdout or 'no output'}")
        cls.results = json.loads(run.stdout)
        # Files are owned by subordinate ids; remove them from inside.
        subprocess.run(["unshare", "--map-auto", "--map-root-user", "rm", "-rf", cls.tmp],
                       capture_output=True, timeout=120)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def outcome(self, name):
        result = self.results[name]
        if isinstance(result, dict) and "error" in result:
            self.fail(f"{name}: {result['error']}")
        if isinstance(result, dict) and "unavailable" in result:
            self.skipTest(f"{name}: optional setpriv feature unavailable: {result['unavailable']}")
        return result

    def assertCode(self, name, code, detail=None):
        result = self.outcome(name)
        self.assertIsInstance(result, list, result)
        self.assertEqual(result[0], code, name)
        if detail is not None:
            self.assertIn(detail, result[1])

    def test_isolated_identity_passes_on_real_eacces(self):
        self.assertIsNone(self.outcome("isolated"))
        self.assertIsNone(self.outcome("isolated_no_groups"))

    def test_identity_failures(self):
        self.assertCode("master_supplementary", "master_group_member")
        self.assertCode("ns_root", "root_identity")
        self.assertCode("outsider", "wrong_account")
        self.assertCode("ambient_caps", "capabilities_present")

    def test_token_failures(self):
        self.assertCode("token_mode_open", "token_readable")
        self.assertCode("token_acl_grant", "token_readable")
        self.assertCode("token_missing", "token_missing")
        self.assertCode("token_dangling_link", "token_missing")
        self.assertCode("token_link_readable", "token_readable")
        self.assertCode("token_link_loop", "token_check_failed", "ELOOP")
        self.assertCode("token_fifo", "token_readable")

    def test_secondary_probes(self):
        self.assertCode("alerts_open", "alerts_accessible")
        self.assertCode("status_open", "status_accessible")
        self.assertIsNone(self.outcome("state_moved"))

    def test_acls(self):
        self.assertCode("default_acl_master_conf", "acl_default", "infraguard-master")
        self.assertCode("extended_acl_notifications", "acl_extended", "notifications")
        self.assertCode("extended_acl_parent", "acl_extended")

    def test_layout(self):
        self.assertCode("notifications_no_setgid", "layout_invalid", "notifications")
        self.assertCode("preferences_wrong_group", "layout_invalid", "preferences")
        self.assertCode("setup_journal_shared", "layout_invalid", "setup_journal")
        self.assertCode("notifications_missing", "layout_missing", "notifications")
        self.assertCode("panel_state_symlink", "layout_invalid", "panel_state")

    def test_effective_identity_groups_and_caps(self):
        access = self.outcome("access")
        zero = "0000000000000000"
        expected = {"panel": (PANEL_ID, [OPERATOR_ID]), "alerts": (MASTER_ID, [NOTIFY_ID]),
                    "operator_api": (MASTER_ID, [OPERATOR_ID]), "outsider": (OUTSIDER_ID, [])}
        for who, (uid, groups) in expected.items():
            row = access[who]
            self.assertEqual((row["uid"], row["gid"], row["groups"], row["CapEff"], row["CapPrm"]),
                             ([uid] * 3, [uid] * 3, groups, zero, zero), who)

    def test_access_matrix(self):
        access = self.outcome("access")
        keys = ("token", "status", "credentials", "preferences", "list_notifications",
                "create_in_notifications", "setup_journal", "append_setup_journal")
        expected = {
            "panel": ("EACCES", "EACCES", "ok", "ok", "ok", "ok", "ok", "ok"),
            "alerts": ("ok", "ok", "EACCES", "ok", "ok", "EACCES", "EACCES", "EACCES"),
            "operator_api": ("ok", "ok", "EACCES", "EACCES", "EACCES", "EACCES", "EACCES",
                             "EACCES"),
            "outsider": ("EACCES",) * 8,
        }
        for who, row in expected.items():
            self.assertEqual(tuple(access[who][k] for k in keys), row, who)
        # The setgid directory gives new files the read group.
        self.assertEqual(access["panel"]["created_group"], NOTIFY_ID)

    def test_production_paths_fail_closed_in_namespace(self):
        """Exact account, real names, no host Master tree: the unpatched
        production check stops at the missing token (never a pass)."""
        result = self.outcome("production")
        self.assertEqual(result["failure"][0], "token_missing")


# The installer's own read check (installer/panel_setup.sh panel_read_check,
# real setpriv to infraguard-panel) on files as an administrator leaves them.
# One tree per case: hash-password's root:root 0600 credentials (D1), a
# hand-installed root:infraguard-panel 0600 key (D2), and the documented modes.
READ_CHECK = r'''
set -u
setup="$1"; base="$2"; P=1001
log_info() { :; }; log_error() { :; }
source "$setup"
for case in documented d1_credentials d2_key; do
    INFRAGUARD_PANEL_ROOT="$base/$case"; PANEL_ROOT="$INFRAGUARD_PANEL_ROOT"
    c="$PANEL_ROOT/etc/infraguard-panel"
    mkdir -p "$c"; chmod 755 "$PANEL_ROOT" "$PANEL_ROOT/etc"; chown 0:$P "$c"; chmod 750 "$c"
    printf '{"credentials": "/etc/infraguard-panel/credentials.json", "tls_cert": "/etc/infraguard-panel/tls.crt", "tls_key": "/etc/infraguard-panel/tls.key"}\n' > "$c/panel.json"
    for f in panel.json tls.crt tls.key credentials.json; do
        [[ -f "$c/$f" ]] || echo x > "$c/$f"; chown 0:$P "$c/$f"; chmod 640 "$c/$f"
    done
    chmod 644 "$c/tls.crt"
    case "$case" in
        d1_credentials) chown 0:0 "$c/credentials.json"; chmod 600 "$c/credentials.json" ;;
        d2_key) chmod 600 "$c/tls.key" ;;
    esac
    out="$(panel_read_check 2>&1)"; rc=$?
    printf '%s\t%s\t%s\n' "$case" "$rc" "$(tr '\n' ' ' <<< "$out")"
done
'''


class InstallerReadCheck(unittest.TestCase):
    """panel_read_check under a real uid switch: the kernel decides."""

    @classmethod
    def setUpClass(cls):
        reason = namespace_unavailable()
        if reason:
            raise unittest.SkipTest(reason)
        cls.tmp = tempfile.mkdtemp(prefix="ig-readcheck-")
        os.chmod(cls.tmp, 0o755)
        lib = os.path.join(cls.tmp, "lib")
        os.mkdir(lib)
        shutil.copy(ROOT / "installer" / "panel_setup.sh", lib)
        for name, text in (("read_check.sh", READ_CHECK), ("passwd", PASSWD), ("group", GROUP)):
            Path(lib, name).write_text(text)
        os.chmod(lib, 0o755)
        for name in os.listdir(lib):
            os.chmod(os.path.join(lib, name), 0o644)
        script = (f"mount --bind {lib}/passwd /etc/passwd && mount --bind {lib}/group /etc/group"
                  f" && exec bash {lib}/read_check.sh {lib}/panel_setup.sh {cls.tmp}")
        run = subprocess.run(["unshare", "--map-auto", "--map-root-user", "--mount",
                              "sh", "-c", script], capture_output=True, text=True, timeout=300)
        subprocess.run(["unshare", "--map-auto", "--map-root-user", "rm", "-rf", cls.tmp],
                       capture_output=True, timeout=120)
        shutil.rmtree(cls.tmp, ignore_errors=True)
        if run.returncode != 0:
            raise AssertionError(f"read-check driver failed (exit {run.returncode}): "
                                 f"{run.stderr or run.stdout or 'no output'}")
        cls.results = {}
        for line in run.stdout.splitlines():
            case, rc, out = line.split("\t", 2)
            cls.results[case] = (int(rc), out)

    def test_documented_modes_are_readable_by_the_panel(self):
        self.assertEqual(self.results["documented"][0], 0, self.results["documented"])

    def test_hash_password_default_root_only_credentials_fail(self):
        rc, out = self.results["d1_credentials"]
        self.assertNotEqual(rc, 0)
        self.assertIn("credentials.json (Permission denied)", out)
        self.assertNotIn("tls.key", out)

    def test_hand_installed_0600_key_fails(self):
        rc, out = self.results["d2_key"]
        self.assertNotEqual(rc, 0)
        self.assertIn("tls.key (Permission denied)", out)
        self.assertNotIn("credentials.json", out)


class PanelReadFiles(unittest.TestCase):
    """The installer layout covers every file the panel opens at start with
    a mode its group can read, and refuses paths the unit cannot see."""

    def installer(self, expression):
        run = subprocess.run(["bash", "-c", f'source "$1"; {expression}', "_",
                              str(ROOT / "installer" / "panel_setup.sh")],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def test_read_files_in_layout_are_group_readable(self):
        import app
        layout = {}
        for line in self.installer('printf "%s\\n" "$PANEL_LAYOUT"').splitlines():
            path, kind, owner, group, mode, match = line.split("|")
            layout[path] = (owner, group, int(mode, 8), match)
        self.assertEqual(app.CONFIG_KEYS, {"origin", "credentials", "tls_cert", "tls_key"})
        for path in ("/etc/infraguard-panel/panel.json", "/etc/infraguard-panel/credentials.json",
                     "/etc/infraguard-panel/tls.crt", "/etc/infraguard-panel/tls.key"):
            owner, group, mode, match = layout[path]
            self.assertEqual((owner, group), ("root", "infraguard-panel"), path)
            self.assertEqual(mode & 0o440, 0o440, path)
            self.assertEqual(mode & 0o022, 0, path)
            self.assertIn(match, ("exact", "read"), path)   # never "mask": keeps root-only modes

    def test_hidden_paths_cover_the_unit_sandbox(self):
        hidden = self.installer('printf "%s" "$PANEL_HIDDEN_PATHS"').split()
        pairs = Templates.directives(self, UNIT)
        values = dict(pairs)
        self.assertEqual((values["ProtectHome"], values["PrivateTmp"]), ("yes", "yes"))
        for path in ["/root", "/home", "/run/user", "/tmp", "/var/tmp"] + \
                [v.lstrip("-") for k, v in pairs if k == "InaccessiblePaths"]:
            self.assertIn(path, hidden)


if __name__ == "__main__":
    unittest.main()
