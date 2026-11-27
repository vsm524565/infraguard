"""Domain reads under the operator service (Master 0.4.6).

The operator service runs the domain backend with the state directory
read-only (ProtectSystem=strict), a private /tmp, and one request at a
time. These tests check, offline, what that needs:

- reads hold the domain lock shared, so a read never sees an apply half
  done, and a writer that holds it too long gives 503, not a wrong answer;
- reads work with no write access to the state, and change nothing in it;
- each backend call's scratch files are removed, even when it is killed;
- a backend timeout stops every process the call started, and fleet
  reads keep working after a domain failure;
- the read path runs with only the tools the lab checks on each host.

    python3 -m unittest tests.test_domain_read_isolation -v
"""

import fcntl
import hashlib
import http.client
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))
sys.path.insert(0, str(ROOT / "tests"))

from test_operator_domains import BACKEND, OTHER, PREFIX, DomainApiTestCase  # noqa: E402

import domain_bridge  # noqa: E402
import infraguard_operator as cli  # noqa: E402
from domain_documents import DOMAIN, at, document, epoch  # noqa: E402

# The tools the read path (list, show) uses; the lab checks each on the hosts.
READ_TOOLS = ("bash", "jq", "flock", "date", "find", "sort", "head", "cut", "xargs",
              "cat", "mktemp", "rm")


def snapshot(root):
    """Every path under root with its type, mode, size, change times and content hash."""
    result = {}
    for path in sorted(Path(root).rglob("*")):
        info = path.lstat()
        digest = (hashlib.sha256(path.read_bytes()).hexdigest()
                  if stat.S_ISREG(info.st_mode) else None)
        result[str(path.relative_to(root))] = (
            stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode), info.st_size,
            info.st_mtime_ns, info.st_ctime_ns, digest)
    return result


class CliTimeoutConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=cli.TIMEOUT)
        self.path_ = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(cli.TIMEOUT)
        self.sock.connect(self.path_)


class DomainReadIsolationTests(DomainApiTestCase):

    def setUp(self):
        super().setUp()
        self.pilot()
        self.lock_path = self.state / "domain" / "lock"
        self.assertTrue(self.lock_path.exists())

    def backend(self, *args, env=None):
        return subprocess.Popen(
            [str(BACKEND), *args, "--now", str(int(time.time()))],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=env or {**os.environ, "INFRAGUARD_MASTER_STATE_DIR": str(self.state)})

    def hold_write_lock(self):
        handle = open(self.lock_path, "a")
        self.addCleanup(handle.close)
        fcntl.flock(handle, fcntl.LOCK_EX)
        return handle

    def fake_backend(self, body):
        path = self.root / "fake-backend.sh"
        path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    # ------------------------------------------------------------- lock

    def test_a_read_waits_for_a_writer(self):
        for args in (("list",), ("show", DOMAIN)):
            with self.subTest(args[0]):
                with open(self.lock_path, "a") as handle:
                    fcntl.flock(handle, fcntl.LOCK_EX)
                    try:
                        process = self.backend(*args)
                        time.sleep(0.6)
                        waited = process.poll() is None
                    finally:
                        fcntl.flock(handle, fcntl.LOCK_UN)
                stdout, stderr = process.communicate(timeout=10)
                self.assertTrue(waited, "the read did not wait for the writer")
                self.assertEqual(process.returncode, 0, stderr)
                self.assertTrue(json.loads(stdout))

    def test_a_writer_holding_the_lock_too_long_gives_503_then_fleet_reads_work(self):
        self.hold_write_lock()
        started = time.monotonic()
        # With the CLI's own timeout (15 s): longer than the backend's
        # 10 s, which is longer than the read lock's 5 s.
        connection = CliTimeoutConnection(self.socket_path)
        try:
            connection.request("GET", f"{PREFIX}/domains")
            response = connection.getresponse()
            status, body = response.status, json.loads(response.read())
        finally:
            connection.close()
        elapsed = time.monotonic() - started
        self.assertEqual(status, 503)
        self.assertEqual(body["error"]["code"], "state_unavailable")
        self.assertLess(elapsed, domain_bridge.BACKEND_TIMEOUT, "the backend's own wait must end first")
        status, _, _ = self.call("GET", f"{PREFIX}/agents")
        self.assertEqual(status, 200)

    # ------------------------------------------------------ read-only state

    def test_reads_work_without_write_access_to_the_state(self):
        domain_root = self.state / "domain"
        paths = [domain_root, *domain_root.rglob("*")]
        modes = {path: stat.S_IMODE(path.lstat().st_mode) for path in paths}

        def restore():
            for path, mode in modes.items():
                path.chmod(mode)

        self.addCleanup(restore)
        for path in sorted(paths, key=lambda p: len(p.parts), reverse=True):
            path.chmod(modes[path] & ~0o222)

        status, body, _ = self.call("GET", f"{PREFIX}/domains")
        self.assertEqual(status, 200)
        self.assertEqual([row["domain"] for row in body["domains"]], sorted([DOMAIN, OTHER]))
        status, body, _ = self.call("GET", f"{PREFIX}/domains/{DOMAIN}")
        self.assertEqual(status, 200)
        self.assertEqual(body["domain"]["domain"], DOMAIN)
        status, _, _ = self.call("GET", f"{PREFIX}/domains/unknown-domain.com")
        self.assertEqual(status, 404)

    def test_reads_change_nothing_in_the_state(self):
        before = snapshot(self.state)
        requests = [
            ("domains", 200), ("domains?limit=1", 200), (f"domains/{DOMAIN}", 200),
            (f"domains/{OTHER}", 200), ("domains/unknown-domain.com", 404),
            ("domains/Not_A_Domain", 400), ("domains?cursor=bad", 400),
            ("domains?limit=0", 400),
        ]
        for target, expected in requests:
            with self.subTest(target):
                status, _, _ = self.call("GET", f"{PREFIX}/{target}")
                self.assertEqual(status, expected)
        self.assertEqual(snapshot(self.state), before)

    # ------------------------------------------------------------ scratch

    def test_scratch_files_are_removed_after_every_call(self):
        scratch_parent = self.root / "tmp"
        scratch_parent.mkdir()
        seen = self.root / "seen-tmpdir"
        fake = self.fake_backend(
            f'printf "%s" "$TMPDIR" > "{seen}"\n'
            'mktemp >/dev/null\n'
            'sleep 8 | cat\n')
        with patch.object(tempfile, "tempdir", str(scratch_parent)):
            # The real backend: success, unknown domain, invalid name.
            self.assertEqual(domain_bridge.get_domain(self.state, DOMAIN)[0], 200)
            self.assertEqual(domain_bridge.get_domain(self.state, "unknown-domain.com")[0], 404)
            self.assertEqual(domain_bridge.list_domains(self.state)[0], 200)
            self.assertEqual(list(scratch_parent.iterdir()), [])
            # A backend killed by the timeout, with a temporary file of its own.
            with patch.object(domain_bridge, "BACKEND", fake), \
                    patch.object(domain_bridge, "BACKEND_TIMEOUT", 1):
                self.assertEqual(domain_bridge.list_domains(self.state)[0], 503)
        used = seen.read_text(encoding="utf-8")
        self.assertTrue(used.startswith(str(scratch_parent) + os.sep), used)
        self.assertFalse(Path(used).exists())
        self.assertEqual(list(scratch_parent.iterdir()), [])

    # ------------------------------------------------- failure isolation

    def test_a_timeout_stops_every_process_the_call_started(self):
        # The fake backend records its own PID and its child's, then waits.
        pid_file = self.root / "backend.pids"
        fake = self.fake_backend(f'echo $$ > "{pid_file}"\nsleep 8 &\necho $! >> "{pid_file}"\nwait\n')
        started = time.monotonic()
        with patch.object(domain_bridge, "BACKEND", fake), \
                patch.object(domain_bridge, "BACKEND_TIMEOUT", 1):
            code, output, error = domain_bridge._read_backend(self.state, "list")
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual((code, output), (1, None))
        self.assertIn("timed out", error)
        pids = [int(line) for line in pid_file.read_text(encoding="utf-8").split()]
        self.assertEqual(len(pids), 2)
        deadline = time.monotonic() + 3
        for pid in pids:
            while True:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                self.assertLess(time.monotonic(), deadline, f"backend process {pid} survived the timeout")
                time.sleep(0.05)

    def test_fleet_reads_work_after_domain_failures(self):
        hanging = self.fake_backend("sleep 8 | cat\n")
        broken = self.fake_backend("echo 'not json'\n")
        for name, fake in (("timeout", hanging), ("invalid output", broken)):
            with self.subTest(name), patch.object(domain_bridge, "BACKEND", fake), \
                    patch.object(domain_bridge, "BACKEND_TIMEOUT", 1):
                for target in ("domains", f"domains/{DOMAIN}"):
                    status, body, _ = self.call("GET", f"{PREFIX}/{target}")
                    self.assertEqual(status, 503)
                    self.assertEqual(body["error"]["code"], "state_unavailable")
                status, _, _ = self.call("GET", f"{PREFIX}/agents")
                self.assertEqual(status, 200)
                status, _, _ = self.call("GET", f"{PREFIX}/incidents")
                self.assertEqual(status, 200)
        status, _, _ = self.call("GET", f"{PREFIX}/domains")
        self.assertEqual(status, 200)

    # ------------------------------------------------- first publication

    def test_apply_holds_the_lock_before_creating_any_domain_state(self):
        # A shim records, at each mkdir the backend runs, whether the lock
        # file exists and is held (a non-blocking shared lock fails).
        fresh = self.root / "fresh"
        fresh.mkdir()
        shims = self.root / "shims"
        shims.mkdir()
        log = self.root / "mkdir.log"
        real_mkdir = shutil.which("mkdir")
        (shims / "mkdir").write_text(
            "#!/bin/bash\n"
            f'lock="{fresh}/domain/lock"\n'
            'if [[ ! -e $lock ]]; then state=absent\n'
            'elif flock -n -s "$lock" true; then state=free\n'
            'else state=held; fi\n'
            f'echo "$state $*" >> "{log}"\n'
            f'exec {real_mkdir} "$@"\n', encoding="utf-8")
        (shims / "mkdir").chmod(0o755)
        doc = document(at("11:59"))
        result = subprocess.run(
            [str(BACKEND), "apply"], capture_output=True, text=True, timeout=60, check=False,
            input=json.dumps({"probe_id": "local-1", "received_at": epoch(doc["slot"]) + 20,
                              "document": doc}),
            env={**os.environ, "PATH": f"{shims}:{os.environ['PATH']}",
                 "INFRAGUARD_MASTER_STATE_DIR": str(fresh)})
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = log.read_text(encoding="utf-8").splitlines()
        state_calls = [line for line in calls if "/domains/" in line or "/notifications/" in line]
        self.assertTrue(state_calls, calls)
        for line in state_calls:
            self.assertTrue(line.startswith("held "), line)

    def test_a_store_with_nothing_published_reads_as_empty_and_is_not_touched(self):
        empty = self.root / "empty"
        (empty / "domain" / "probes").mkdir(parents=True)   # a probe registered, no result yet
        before = snapshot(empty)
        env = {**os.environ, "INFRAGUARD_MASTER_STATE_DIR": str(empty)}
        listed = subprocess.run([str(BACKEND), "list"], capture_output=True, text=True,
                                env=env, timeout=30, check=False)
        self.assertEqual((listed.returncode, json.loads(listed.stdout)), (0, {"domains": []}))
        shown = subprocess.run([str(BACKEND), "show", DOMAIN], capture_output=True, text=True,
                               env=env, timeout=30, check=False)
        self.assertEqual(shown.returncode, 3)
        self.assertEqual(snapshot(empty), before)   # no lock file created by a read
        self.assertEqual(domain_bridge.list_domains(empty)[0], 200)
        self.assertEqual(domain_bridge.get_domain(empty, DOMAIN)[0], 404)

    def test_published_state_without_its_lock_is_unavailable(self):
        self.lock_path.unlink()
        for args in (("list",), ("show", DOMAIN)):
            with self.subTest(args[0]):
                process = self.backend(*args)
                _, stderr = process.communicate(timeout=30)
                self.assertEqual(process.returncode, 1)
                self.assertIn("without its lock", stderr)
        for target in ("domains", f"domains/{DOMAIN}"):
            status, body, _ = self.call("GET", f"{PREFIX}/{target}")
            self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))
        self.assertFalse(self.lock_path.exists())   # a read never creates it

    # ------------------------------------------------- scratch and scope

    def test_a_scratch_directory_that_cannot_be_created_gives_503(self):
        with patch.object(tempfile, "mkdtemp", side_effect=OSError(28, "No space left on device")):
            for target in ("domains", f"domains/{DOMAIN}"):
                status, body, _ = self.call("GET", f"{PREFIX}/{target}")
                self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))
            status, _, _ = self.call("GET", f"{PREFIX}/agents")
            self.assertEqual(status, 200)
        status, _, _ = self.call("GET", f"{PREFIX}/domains")
        self.assertEqual(status, 200)

    def test_only_reads_run_in_their_own_session(self):
        fake = self.fake_backend('echo "{\\"pid\\": $$, \\"sid\\": $(ps -o sid= -p $$)}"\n')
        with patch.object(domain_bridge, "BACKEND", fake):
            _, read, _ = domain_bridge._read_backend(self.state, "list")
            _, write, _ = domain_bridge._backend(self.state, "apply", stdin="{}")
        self.assertEqual(read["sid"], read["pid"], "a read leads its own session")
        self.assertEqual(write["sid"], os.getsid(0), "apply stays in the caller's session")

    # ------------------------------------------------------ dependencies

    def test_the_read_path_needs_only_the_declared_tools(self):
        tools = self.root / "bin"
        tools.mkdir()
        for name in READ_TOOLS:
            found = shutil.which(name)
            self.assertIsNotNone(found, name)
            (tools / name).symlink_to(found)
        limited = {"PATH": str(tools), "LC_ALL": "C",
                   "INFRAGUARD_MASTER_STATE_DIR": str(self.state)}
        full = {**os.environ, "INFRAGUARD_MASTER_STATE_DIR": str(self.state)}
        for args in (("list",), ("show", DOMAIN)):
            with self.subTest(args[0]):
                now = str(int(time.time()))
                results = [subprocess.run([str(BACKEND), *args, "--now", now], capture_output=True,
                                          text=True, env=env, timeout=30, check=False)
                           for env in (limited, full)]
                self.assertEqual(results[0].returncode, 0, results[0].stderr)
                self.assertEqual(results[0].stdout, results[1].stdout)
