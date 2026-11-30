"""Domain bridge: probe submissions through the Master receiver.

A real receiver (master/receiver.py) runs on a local port with a temporary
state directory. Probes have real Ed25519 keys and are registered with
master/domain-probes.sh; documents are sent with domain-monitor/domain-submit.py.
The last test runs the whole chain: dispatcher, spool, submitter, receiver,
backend. Offline: everything is on 127.0.0.1.

    python3 -m unittest tests.test_domain_bridge -v
"""

import base64
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))

import domain_bridge  # noqa: E402
import receiver  # noqa: E402
from tests.domain_documents import DOMAIN, document, iso  # noqa: E402

PROBES = ROOT / "master" / "domain-probes.sh"
SUBMIT = ROOT / "domain-monitor" / "domain-submit.py"
DISPATCH = ROOT / "domain-monitor" / "domain-dispatch.sh"


def current_slot(offset_minutes=0):
    now = int(time.time())
    return iso(now - now % 60 + offset_minutes * 60)


class Master:
    """A receiver on 127.0.0.1 with its own state directory."""

    def __init__(self, test):
        self.tmp = Path(tempfile.mkdtemp())
        test.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        self.state = self.tmp / "master"
        self.state.mkdir()
        patcher = patch.object(receiver, "MASTER_STATE_DIR", str(self.state))
        patcher.start()
        test.addCleanup(patcher.stop)
        self.server = HTTPServer(("127.0.0.1", 0), receiver.InfraGuardHandler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        test.addCleanup(self.stop)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.env = {**os.environ, "INFRAGUARD_MASTER_STATE_DIR": str(self.state)}

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def probes(self, *args):
        return subprocess.run([str(PROBES), *args], capture_output=True, text=True,
                              env=self.env, timeout=30, check=False)

    def post(self, body, raw=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            data = raw if raw is not None else json.dumps(body).encode()
            connection.request("POST", "/api/v1/domain-results", body=data,
                               headers=headers or {"Content-Type": "application/json"})
            response = connection.getresponse()
            return response.status, json.loads(response.read() or b"{}")
        finally:
            connection.close()


class Probe:
    """A probe host: key pair, configuration file, submitter."""

    def __init__(self, test, master, probe_id="local-1", register=True, domains=(DOMAIN,)):
        self.dir = Path(tempfile.mkdtemp())
        test.addCleanup(subprocess.run, ["rm", "-rf", str(self.dir)])
        self.id = probe_id
        self.key = self.dir / "domain-probe.key"
        self.conf = self.dir / "domain-probe.conf"
        self.conf.write_text(f"MASTER_URL={master.url}\nPROBE_ID={probe_id}\n"
                             f"PRIVATE_KEY={self.key}\n")
        self.env = {**os.environ, "INFRAGUARD_DOMAIN_PROBE_CONF": str(self.conf)}
        init = subprocess.run([sys.executable, str(SUBMIT), "init-key"], capture_output=True,
                              text=True, env=self.env, timeout=30, check=True)
        self.public_pem = init.stdout
        if register:
            args = ["add", probe_id, "--public-key", str(self.key.with_suffix(".pub"))]
            for domain in domains:
                args += ["--domain", domain]
            result = master.probes(*args)
            assert result.returncode == 0, result.stderr

    def submit(self, doc):
        text = doc if isinstance(doc, str) else json.dumps(doc)
        return subprocess.run([sys.executable, str(SUBMIT)], input=text, capture_output=True,
                              text=True, env=self.env, timeout=60, check=False)

    def signed(self, doc_text, stamp=None, probe_id=None):
        """A submission body signed with this probe's key (for raw tests)."""
        stamp = stamp or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        probe_id = probe_id or self.id
        message = domain_bridge.canonical(probe_id, stamp, doc_text)
        path = self.dir / "message"
        path.write_text(message)
        signature = subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey",
                                    str(self.key), "-in", str(path)],
                                   capture_output=True, check=True).stdout
        return {"protocol": domain_bridge.PROTOCOL, "probe_id": probe_id, "timestamp": stamp,
                "document": doc_text,
                "signature": {"algorithm": "Ed25519",
                              "value": base64.b64encode(signature).decode()}}


class Submission(unittest.TestCase):
    def setUp(self):
        self.master = Master(self)
        self.probe = Probe(self, self.master)

    def domains(self):
        status, body = domain_bridge.list_domains(self.master.state)
        self.assertEqual(status, 200)
        return body["domains"]

    def test_accepted_then_duplicate(self):
        doc = document(current_slot())
        result = self.probe.submit(doc)
        self.assertEqual(result.returncode, 0, result.stderr)
        [row] = self.domains()
        self.assertEqual((row["domain"], row["primary"]["status"]), (DOMAIN, "UP"))
        again = self.probe.submit(doc)
        self.assertEqual(again.returncode, 0, again.stderr)
        status, body = self.master.post(self.probe.signed(json.dumps(doc)))
        self.assertEqual((status, body["status"]), (200, "duplicate"))

    def test_identity_comes_from_the_key(self):
        # Same probe ID, a different key: refused, nothing stored.
        other = Probe(self, self.master, register=False)
        result = other.submit(document(current_slot()))
        self.assertEqual(result.returncode, 78)
        self.assertIn("(403): Probe authentication failed.", result.stderr)
        self.assertEqual(self.domains(), [])

    def test_unknown_probe_gets_the_same_answer(self):
        stranger = Probe(self, self.master, probe_id="stranger", register=False)
        result = stranger.submit(document(current_slot()))
        self.assertEqual(result.returncode, 78)
        self.assertIn("(403): Probe authentication failed.", result.stderr)

    def test_probe_only_submits_its_domains(self):
        other = Probe(self, self.master, probe_id="other", domains=("example.com",))
        result = other.submit(document(current_slot()))
        self.assertEqual(result.returncode, 78)
        self.assertIn("not assigned to vivekshyamm.com", result.stderr)

    def test_tampered_document_is_refused(self):
        signed = self.probe.signed(json.dumps(document(current_slot())))
        signed["document"] = json.dumps(document(current_slot(), apex="FAIL"))
        status, body = self.master.post(signed)
        self.assertEqual((status, body["reason"]), (403, "Probe authentication failed."))

    def test_old_signature_is_refused(self):
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 600))
        status, body = self.master.post(self.probe.signed(json.dumps(document(current_slot())),
                                                          stamp=old))
        self.assertEqual(status, 403)
        self.assertIn("timestamp", body["reason"])

    def test_stale_request_never_reaches_openssl(self):
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 600))
        body = self.probe.signed(json.dumps(document(current_slot())), stamp=old)
        with patch.object(domain_bridge, "verify_signature") as verify:
            status, _ = domain_bridge.ingest(body, self.master.state)
        self.assertEqual(status, 403)
        verify.assert_not_called()

    def test_document_outside_the_contract_is_refused(self):
        doc = document(current_slot())
        doc["observations"][0]["outcome"] = "UP"
        result = self.probe.submit(doc)
        self.assertEqual(result.returncode, 1)
        self.assertIn("(400): Document does not match the observation contract.", result.stderr)

    def test_malformed_submissions(self):
        good = self.probe.signed(json.dumps(document(current_slot())))
        cases = {
            "extra field": dict(good, extra=1),
            "wrong protocol": dict(good, protocol="infraguard.domain-results/2"),
            "document not a string": dict(good, document={"a": 1}),
            "probe id path": dict(good, probe_id="../registry"),
            "signature not base64": dict(good, signature={"algorithm": "Ed25519", "value": "%%"}),
        }
        for label, body in cases.items():
            with self.subTest(label):
                status, _ = self.master.post(body)
                self.assertEqual(status, 400)
        status, _ = self.master.post(None, raw=b"{not json")
        self.assertEqual(status, 400)

    def test_oversized_body_is_refused_unread(self):
        status, body = self.master.post(None, raw=b"{}", headers={
            "Content-Type": "application/json",
            "Content-Length": str(domain_bridge.MAX_BODY_BYTES + 1)})
        self.assertEqual(status, 413)

    def test_removed_probe_is_refused(self):
        self.assertEqual(self.master.probes("remove", "local-1").returncode, 0)
        result = self.probe.submit(document(current_slot()))
        self.assertEqual(result.returncode, 78)

    def test_backend_failure_means_retry(self):
        (self.master.state / "domain" / "domains").mkdir(parents=True)
        (self.master.state / "domain" / "domains").chmod(0o500)
        self.addCleanup((self.master.state / "domain" / "domains").chmod, 0o700)
        result = self.probe.submit(document(current_slot()))
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("Master answered 503", result.stderr)

    def test_unreachable_master_means_retry(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.probe.conf.write_text(f"MASTER_URL=http://127.0.0.1:{port}\nPROBE_ID=local-1\n"
                                   f"PRIVATE_KEY={self.probe.key}\n")
        result = self.probe.submit(document(current_slot()))
        self.assertEqual(result.returncode, 75)
        self.assertIn("Master unreachable", result.stderr)

    def test_local_configuration_problems_exit_78(self):
        self.probe.key.unlink()
        self.assertEqual(self.probe.submit(document(current_slot())).returncode, 78)
        self.probe.conf.write_text("MASTER_URL=http://host/path\nPROBE_ID=local-1\n")
        self.assertEqual(self.probe.submit(document(current_slot())).returncode, 78)


class Registration(unittest.TestCase):
    def setUp(self):
        self.master = Master(self)

    def test_key_file_is_private(self):
        probe = Probe(self, self.master)
        self.assertEqual(probe.key.stat().st_mode & 0o777, 0o600)
        self.assertIn("BEGIN PUBLIC KEY", probe.public_pem)
        listed = json.loads(self.master.probes("list").stdout)["probes"]
        self.assertEqual([(p["probe_id"], p["domains"]) for p in listed], [("local-1", [DOMAIN])])

    def test_rejections(self):
        rsa = self.master.tmp / "rsa.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-out", str(rsa)],
                       capture_output=True, check=True)
        rsa_pub = self.master.tmp / "rsa.pub"
        subprocess.run(["openssl", "pkey", "-in", str(rsa), "-pubout", "-out", str(rsa_pub)],
                       capture_output=True, check=True)
        cases = {
            "not an Ed25519 public key": ["add", "p1", "--public-key", str(rsa_pub),
                                          "--domain", DOMAIN],
            "probe ID must be": ["add", "../x", "--public-key", str(rsa_pub), "--domain", DOMAIN],
            "not a lowercase .com domain": ["add", "p1", "--public-key", str(rsa_pub),
                                            "--domain", "example.org"],
            "at least one --domain": ["add", "p1", "--public-key", str(rsa_pub)],
            "no probe p9": ["remove", "p9"],
        }
        for expected, args in cases.items():
            with self.subTest(expected):
                result = self.master.probes(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn(expected, result.stderr)


class Reads(unittest.TestCase):
    def setUp(self):
        self.master = Master(self)
        self.probe = Probe(self, self.master)

    def test_list_and_detail(self):
        slot = current_slot()
        self.assertEqual(self.probe.submit(document(slot)).returncode, 0)
        status, body = domain_bridge.get_domain(self.master.state, DOMAIN)
        self.assertEqual((status, body["api_version"]), (200, "1"))
        self.assertEqual(body["domain"]["primary"]["slot"], slot)
        self.assertEqual(domain_bridge.get_domain(self.master.state, "example.com")[0], 404)
        self.assertEqual(domain_bridge.get_domain(self.master.state, "../etc")[0], 400)

    def test_unavailable_state_is_not_stale(self):
        slot = current_slot()
        self.probe.submit(document(slot))
        later = int(time.time()) + 3600
        status, body = domain_bridge.list_domains(self.master.state, now=later)
        self.assertEqual((status, body["domains"][0]["freshness"]), (200, "stale"))
        domain_dir = self.master.state / "domain"
        domain_dir.chmod(0o000)
        self.addCleanup(domain_dir.chmod, 0o750)
        status, body = domain_bridge.list_domains(self.master.state)
        self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))



class Packaging(unittest.TestCase):
    MANIFEST = ROOT / "packaging" / "manifests" / "master.files"

    def manifest(self):
        return self.MANIFEST.read_text().splitlines()

    def test_master_package_ships_every_integrated_domain_program(self):
        manifest = self.manifest()
        for path in sorted((ROOT / "master").glob("domain*")):
            with self.subTest(path.name):
                if path.name == "domain_setup_save.py":
                    # The create-only backend ships when its operator route is integrated.
                    self.assertNotIn(f"master/{path.name}", manifest)
                else:
                    self.assertIn(f"master/{path.name}", manifest)

    def test_master_package_ships_the_dispatcher_and_what_it_sources(self):
        # domain_setup runs the dispatcher, which sources these at start.
        manifest = self.manifest()
        self.assertIn("domain-monitor/domain-dispatch.sh", manifest)
        sourced = re.findall(r'^source "\$DISPATCH_DIR/([^"]+)"', DISPATCH.read_text(), re.M)
        self.assertEqual(sorted(sourced), ["schedule.sh", "spool.sh"])
        for name in sourced:
            with self.subTest(name):
                self.assertIn(f"domain-monitor/{name}", manifest)

    def test_packaged_preview_runs_from_the_installed_layout(self):
        """Builds the Master package in a scratch tree, unpacks it as the
        installer does, and runs the preview there: the dispatcher path
        resolves inside the package and the operator API imports it."""
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        tree = work / "tree"
        (tree / "packaging").mkdir(parents=True)
        for name in ("build-master.sh", "install-master.sh"):
            shutil.copy2(ROOT / "packaging" / name, tree / "packaging" / name)
        shutil.copytree(ROOT / "packaging" / "manifests", tree / "packaging" / "manifests")
        for line in self.manifest():
            if line and not line.startswith("#"):
                source = line.split(" -> ")[0]
                (tree / source).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / source, tree / source)
        build = subprocess.run(["bash", str(tree / "packaging" / "build-master.sh")],
                               capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(build.returncode, 0, build.stderr)
        [archive] = (tree / "packaging" / "dist-master").glob("infraguard-master-*.tar.gz")
        with tarfile.open(archive) as package:
            package.extractall(work / "install", filter="data")
        [installed] = (work / "install").iterdir()
        dispatcher = installed / "domain-monitor" / "domain-dispatch.sh"
        self.assertTrue(os.access(dispatcher, os.X_OK))

        program = (
            "import json, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import domain_setup, operator_api\n"
            "print(json.dumps({'dispatch': str(domain_setup.DISPATCH),\n"
            "                  'route': operator_api.domain_setup is domain_setup,\n"
            "                  'result': domain_setup.preview({'domain': 'example.com'},\n"
            "                                                 now=1795000000)}))\n")
        run = subprocess.run([sys.executable, "-I", "-c", program, str(installed / "master")],
                             capture_output=True, text=True, timeout=60, check=False,
                             cwd=work)
        self.assertEqual(run.returncode, 0, run.stderr)
        answer = json.loads(run.stdout)
        self.assertEqual(answer["dispatch"], str(dispatcher.resolve()))
        self.assertTrue(answer["route"])
        result = answer["result"]
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(len(result["next_runs"]["dns"]), 3)
        self.assertEqual(result["config"]["domains"][0]["domain"], "example.com")

STAND_IN_PROBE = f"""#!/usr/bin/env python3
# Prints a contract-valid document for the --slot and --checks it is given.
import json, sys
sys.path.insert(0, {str(ROOT)!r})
from tests.domain_documents import document
args = sys.argv[1:]
slot = args[args.index("--slot") + 1]
checks = args[args.index("--checks") + 1].split(",")
print(json.dumps(document(slot, checks=tuple(checks))))
"""


class Chain(unittest.TestCase):
    def test_dispatcher_to_master(self):
        master = Master(self)
        probe = Probe(self, master)
        stand_in = probe.dir / "probe"
        stand_in.write_text(STAND_IN_PROBE)
        stand_in.chmod(0o755)
        config = probe.dir / "domains.json"
        # http (:15) and mail_dns (:30) are off: the stand-in document has no
        # rows for them, and the dispatcher's 10-minute grace window would
        # otherwise schedule them at some wall-clock minutes.
        config.write_text(json.dumps({"schema": "infraguard.domain-config", "schema_version": 1,
                                      "domains": [{"domain": DOMAIN, "checks": {
                                          "http": {"enabled": False},
                                          "mail_dns": {"enabled": False}}}]}))
        env = {**probe.env, "INFRAGUARD_STATE_DIR": str(probe.dir / "state"),
               "INFRAGUARD_DOMAIN_PROBE": str(stand_in),
               "INFRAGUARD_DOMAIN_SUBMITTER": str(SUBMIT)}
        now = current_slot()
        result = subprocess.run([str(DISPATCH), "run", "-v", "--config", str(config),
                                 "--now", now], capture_output=True, text=True, env=env,
                                timeout=120, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        # One document, or two when an hourly slot falls in the grace window.
        self.assertRegex(result.stderr, r"INFO domain-dispatch: [12] document\(s\) delivered")
        self.assertNotIn("ERROR", result.stderr)
        self.assertEqual(list((probe.dir / "state" / "domain" / "spool").glob("*.json")), [])
        status, body = domain_bridge.list_domains(master.state)
        [row] = body["domains"]
        self.assertEqual((row["primary"]["slot"], row["freshness"]), (now, "fresh"))


if __name__ == "__main__":
    unittest.main()
