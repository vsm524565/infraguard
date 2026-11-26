"""Operator API over a temporary Unix socket (roadmap step 2, read-only).

A real server on a socket in a temporary directory, real HTTP requests:
answers match the projections, errors are stable, the API is read-only,
the socket is not world-accessible, and the caller's user ID is known.
"""

import errno
import http.client
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))
sys.path.insert(0, str(ROOT / "tests"))

import operator_api  # noqa: E402
import operator_fixtures as fx  # noqa: E402
import operator_view  # noqa: E402
from operator_view import OperatorView, encode_cursor  # noqa: E402


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=5)
        self.path_ = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(self.path_)


class ApiTestCase(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = fx.build(self.root)
        self.socket_path = str(self.root / "operator.sock")

        # The projections use the real clock in the server; pin it.
        clock = patch.object(operator_view.time, "time", return_value=fx.NOW)
        clock.start()
        self.addCleanup(clock.stop)

        self.server = operator_api.OperatorServer(self.socket_path, self.state)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()

        def stop():
            self.server.shutdown()
            thread.join(timeout=5)
            self.server.server_close()

        self.addCleanup(stop)

    def call(self, method, target, body=None):
        connection = UnixConnection(self.socket_path)
        try:
            connection.request(method, target, body=body)
            response = connection.getresponse()
            data = response.read()
            return response.status, (json.loads(data) if data else None), response
        finally:
            connection.close()

    def get(self, target):
        status, body, _ = self.call("GET", target)
        return status, body

    def call_at(self, path, target):
        connection = UnixConnection(path)
        try:
            connection.request("GET", target)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()


class ContractTests(ApiTestCase):

    def test_reads_match_the_projections(self):
        view = OperatorView(self.state, now=fx.NOW)
        cases = [
            ("/api/v1/operator/agents", view.agents()),
            ("/api/v1/operator/agents?limit=2", view.agents(limit="2")),
            (f"/api/v1/operator/agents/{fx.ONLINE}?changes=1", view.agent(fx.ONLINE, changes="1")),
            ("/api/v1/operator/incidents?condition=all", view.incidents(condition="all")),
            (f"/api/v1/operator/incidents/{fx.INCIDENT_CRON}", view.incident(fx.INCIDENT_CRON)),
        ]
        for target, expected in cases:
            with self.subTest(target=target):
                self.assertEqual(self.get(target), (200, expected))

    def test_cursor_round_trip_over_http(self):
        status, first = self.get("/api/v1/operator/agents?limit=1")
        status2, second = self.get(f"/api/v1/operator/agents?limit=1&cursor={first['next_cursor']}")

        self.assertEqual((status, status2), (200, 200))
        self.assertNotEqual(first["agents"][0]["agent_id"], second["agents"][0]["agent_id"])

    def test_errors_have_stable_codes(self):
        cases = [
            ("/api/v1/operator/nothing", 404, "not_found"),
            ("/api/v1/other", 404, "not_found"),
            ("/api/v1/operator/agents/44444444-4444-4444-8444-444444444444", 404, "not_found"),
            ("/api/v1/operator/agents/not-a-uuid", 400, "invalid_request"),
            ("/api/v1/operator/agents?limit=9999", 400, "invalid_request"),
            ("/api/v1/operator/agents?sort=name", 400, "invalid_request"),
            ("/api/v1/operator/agents?limit=1&limit=2", 400, "invalid_request"),
            ("/api/v1/operator/incidents?condition", 400, "invalid_request"),
            ("/api/v1/operator/incidents/" + "z" * 32, 400, "invalid_request"),
            ("/api/v1/operator/agents?" + "a" * 3000, 414, "invalid_request"),
        ]
        for target, status, code in cases:
            with self.subTest(target=target[:60]):
                got_status, body = self.get(target)
                self.assertEqual((got_status, body["error"]["code"]), (status, code))
                self.assertTrue(body["error"]["message"])

    def test_bad_limits_and_cursors_get_400_not_a_dropped_connection(self):
        """Regressions: these raised inside the handler, so the client got
        no HTTP answer at all."""
        cases = [
            "/api/v1/operator/agents?limit=%C2%B2",
            "/api/v1/operator/agents?limit=%D9%A1",
            f"/api/v1/operator/agents/{fx.ONLINE}?changes=%C2%B2",
            "/api/v1/operator/incidents?limit=%C2%B2",
            "/api/v1/operator/agents?cursor=" + encode_cursor([1, "x"]),
            "/api/v1/operator/incidents?condition=all&cursor=" + encode_cursor(["a", "b"]),
        ]
        for target in cases:
            with self.subTest(target=target):
                status, body = self.get(target)
                self.assertEqual((status, body["error"]["code"]), (400, "invalid_request"))
        self.assertEqual(self.get("/api/v1/operator/agents")[0], 200)  # still serving

    @unittest.skipIf(os.geteuid() == 0, "root can read a mode 000 directory")
    def test_unreadable_registry_is_503(self):
        registry = self.state / "registry"
        registry.chmod(0)
        self.addCleanup(registry.chmod, 0o755)

        for target in ("/api/v1/operator/agents", f"/api/v1/operator/agents/{fx.ONLINE}"):
            with self.subTest(target=target):
                status, body = self.get(target)
                self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))

    def test_state_unavailable_is_503(self):
        self.server.state_dir = self.root / "gone"
        status, body = self.get("/api/v1/operator/agents")

        self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))

    def test_read_only(self):
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                status, body, response = self.call(
                    method, f"/api/v1/operator/incidents/{fx.INCIDENT_DISK}/acknowledge", body=b"{}")
                self.assertEqual((status, body["error"]["code"]), (405, "method_not_allowed"))
                self.assertEqual(response.getheader("Allow"), "GET")

        incident = self.state / "alerts" / "incidents" / "open" / f"{fx.INCIDENT_DISK}.json"
        self.assertFalse(json.loads(incident.read_text())["acknowledged"])

    def test_responses_are_not_cached(self):
        _, _, response = self.call("GET", "/api/v1/operator/agents")
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertEqual(response.getheader("Content-Type"), "application/json")


class SocketTests(ApiTestCase):

    def test_socket_is_owner_and_group_only(self):
        mode = os.stat(self.socket_path).st_mode

        self.assertTrue(stat.S_ISSOCK(mode))
        self.assertEqual(stat.S_IMODE(mode), 0o660)

    def test_caller_uid_is_known(self):
        self.get("/api/v1/operator/agents")
        self.assertEqual(self.server.last_peer_uid, os.getuid())

    def test_a_second_server_on_a_live_socket_is_refused(self):
        with self.assertRaises(OSError) as caught:
            operator_api.OperatorServer(self.socket_path, self.state)
        self.assertIn("already running", str(caught.exception))
        self.assertEqual(self.get("/api/v1/operator/agents")[0], 200)  # the first still serves

    def test_regular_file_at_the_path_is_never_replaced(self):
        path = self.root / "not-a-socket"
        path.write_text("keep me")

        with self.assertRaises(OSError):
            operator_api.OperatorServer(str(path), self.state)
        self.assertEqual(path.read_text(), "keep me")

    def foreign_listener(self, name):
        """A live socket at a path whose lock nobody holds: a listener that
        does not cooperate (for example an older version)."""
        path = str(self.root / name)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(path)
        listener.listen(1)
        self.addCleanup(listener.close)
        return path

    def test_foreign_live_listener_is_refused(self):
        path = self.foreign_listener("foreign.sock")
        with self.assertRaises(OSError) as caught:
            operator_api.OperatorServer(path, self.state)
        self.assertIn("already listening", str(caught.exception))
        self.assertTrue(stat.S_ISSOCK(os.stat(path).st_mode))

    def test_ambiguous_probe_failure_keeps_the_socket(self):
        """Only ECONNREFUSED proves a socket stale. A refused permission or
        a full backlog may hide a live server: refuse to start, keep it."""
        path = self.foreign_listener("ambiguous.sock")
        before = operator_api.identity(os.lstat(path))
        for failure in (PermissionError(errno.EACCES, "Permission denied"),
                        BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"),
                        TimeoutError("timed out")):
            with self.subTest(failure=type(failure).__name__):
                with patch.object(socket.socket, "connect", side_effect=failure):
                    with self.assertRaises(OSError) as caught:
                        operator_api.OperatorServer(path, self.state)
                self.assertIn("not replacing it", str(caught.exception))
                self.assertEqual(operator_api.identity(os.lstat(path)), before)
                # The refused start released its lock: a later start can lock.
                fd = operator_api.OperatorServer._acquire_lock(type("L", (), {
                    "lock_path": Path(path + ".lock"), "socket_path": path})())
                os.close(fd)

    def test_exiting_server_never_removes_a_socket_it_did_not_create(self):
        # The path now holds someone else's socket (the first server's file
        # was removed by hand and replaced). On exit the first server must
        # leave it alone.
        os.unlink(self.socket_path)
        other = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        other.bind(self.socket_path)
        self.addCleanup(other.close)
        theirs = operator_api.identity(os.lstat(self.socket_path))

        self.server.server_close()

        self.assertEqual(operator_api.identity(os.lstat(self.socket_path)), theirs)

    def test_stale_removal_spares_a_socket_created_meanwhile(self):
        path = str(self.root / "race.sock")
        old = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old.bind(path)
        old.close()
        seen = os.lstat(path)          # what the probe looked at
        os.unlink(path)                # meanwhile: replaced by another socket
        new = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        new.bind(path)
        self.addCleanup(new.close)
        created = operator_api.identity(os.lstat(path))

        holder = type("Holder", (), {"socket_path": Path(path)})()
        operator_api.OperatorServer._unlink_if_same(holder, seen)

        self.assertTrue(os.path.exists(path))
        self.assertEqual(operator_api.identity(os.lstat(path)), created)

        # The same file it looked at is removed.
        operator_api.OperatorServer._unlink_if_same(holder, os.lstat(path))
        self.assertFalse(os.path.exists(path))

    def test_lock_held_elsewhere_blocks_reclaiming_a_stale_socket(self):
        """A stale-looking socket is not reclaimed while another instance
        holds the lock: it may be between bind and listen, which also
        answers ECONNREFUSED."""
        path = str(self.root / "starting.sock")
        half = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        half.bind(path)                      # bound, not yet listening
        self.addCleanup(half.close)
        holder = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, holder)
        import fcntl
        fcntl.flock(holder, fcntl.LOCK_EX)
        before = operator_api.identity(os.lstat(path))

        with self.assertRaises(OSError) as caught:
            operator_api.OperatorServer(path, self.state)

        self.assertIn("already running", str(caught.exception))
        self.assertEqual(operator_api.identity(os.lstat(path)), before)

    def test_symlink_at_the_lock_path_is_refused(self):
        path = str(self.root / "linked.sock")
        target = self.root / "elsewhere"
        target.write_text("keep me")
        os.symlink(target, path + ".lock")

        with self.assertRaises(OSError):
            operator_api.OperatorServer(path, self.state)
        self.assertEqual(target.read_text(), "keep me")
        self.assertFalse(os.path.exists(path))

    def test_concurrent_startup_has_exactly_one_winner(self):
        path = str(self.root / "race.sock")
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(path)
        stale.close()                        # a stale socket to fight over
        contenders = 8
        barrier = threading.Barrier(contenders)
        started, refused, lock = [], [], threading.Lock()

        def contend():
            barrier.wait()
            try:
                server = operator_api.OperatorServer(path, self.state)
            except OSError as failure:
                with lock:
                    refused.append(str(failure))
            else:
                with lock:
                    started.append(server)

        threads = [threading.Thread(target=contend) for _ in range(contenders)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(len(started), 1, refused)
        self.assertEqual(len(refused), contenders - 1)
        winner = started[0]
        self.assertEqual(operator_api.identity(os.lstat(path)), winner.socket_identity)
        serving = threading.Thread(target=winner.serve_forever, daemon=True)
        serving.start()
        try:
            self.assertEqual(self.call_at(path, "/api/v1/operator/agents")[0], 200)
        finally:
            winner.shutdown()
            serving.join(timeout=5)
            winner.server_close()
        self.assertFalse(os.path.exists(path))

    def test_start_during_shutdown_never_loses_the_new_socket(self):
        """A new instance retrying while the old one stops either waits
        for the lock or starts after the old one has removed its socket:
        the socket that remains is always the live server's."""
        for _ in range(20):
            path = str(self.root / "handover.sock")
            old = operator_api.OperatorServer(path, self.state)
            result = {}

            def successor():
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    try:
                        result["server"] = operator_api.OperatorServer(path, self.state)
                        return
                    except OSError:
                        time.sleep(0.001)

            thread = threading.Thread(target=successor)
            thread.start()
            old.server_close()
            thread.join(timeout=10)

            new = result["server"]
            try:
                self.assertEqual(operator_api.identity(os.lstat(path)), new.socket_identity)
            finally:
                new.server_close()
            self.assertFalse(os.path.exists(path))

    def test_stale_socket_is_replaced(self):
        stale = str(self.root / "stale.sock")
        leftover = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        leftover.bind(stale)
        leftover.close()  # file stays, nobody listens

        server = operator_api.OperatorServer(stale, self.state)
        try:
            self.assertTrue(stat.S_ISSOCK(os.stat(stale).st_mode))
        finally:
            server.server_close()
        self.assertFalse(os.path.exists(stale))  # removed on close


class EntryPointTests(unittest.TestCase):

    def test_service_start_and_sigterm_stop(self):
        """The real entry point, as the service will run it: listens on
        the configured socket and removes it when stopped with SIGTERM."""
        import signal
        import subprocess
        import time

        with tempfile.TemporaryDirectory() as temp:
            state = fx.build(temp)
            sock = Path(temp) / "op.sock"
            env = dict(os.environ, INFRAGUARD_MASTER_STATE_DIR=str(state),
                       INFRAGUARD_MASTER_CONFIG_FILE=str(Path(temp) / "none"),
                       INFRAGUARD_OPERATOR_SOCKET=str(sock))
            process = subprocess.Popen([sys.executable, str(ROOT / "master" / "operator_api.py")],
                                       env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            try:
                for _ in range(50):
                    if sock.exists():
                        break
                    time.sleep(0.1)
                self.assertTrue(stat.S_ISSOCK(os.stat(sock).st_mode))
            finally:
                process.send_signal(signal.SIGTERM)
                output = process.communicate(timeout=10)[0].decode()

            self.assertEqual(process.returncode, 0, output)
            self.assertFalse(sock.exists())

    def test_restart_after_sigkill(self):
        """A killed server leaves a stale socket; the kernel releases its
        lock, so the next start reclaims the socket without manual work."""
        import signal
        import subprocess
        import time

        with tempfile.TemporaryDirectory() as temp:
            state = fx.build(temp)
            sock = Path(temp) / "op.sock"
            env = dict(os.environ, INFRAGUARD_MASTER_STATE_DIR=str(state),
                       INFRAGUARD_MASTER_CONFIG_FILE=str(Path(temp) / "none"),
                       INFRAGUARD_OPERATOR_SOCKET=str(sock))
            process = subprocess.Popen([sys.executable, str(ROOT / "master" / "operator_api.py")],
                                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(50):
                if sock.exists():
                    break
                time.sleep(0.1)
            process.send_signal(signal.SIGKILL)
            process.wait(timeout=10)
            self.assertTrue(stat.S_ISSOCK(os.stat(sock).st_mode))  # left behind

            server = operator_api.OperatorServer(str(sock), state)
            try:
                self.assertEqual(operator_api.identity(os.lstat(sock)), server.socket_identity)
            finally:
                server.server_close()


if __name__ == "__main__":
    unittest.main()
