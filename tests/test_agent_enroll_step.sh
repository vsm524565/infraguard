#!/usr/bin/env bash
# Exercise the production command from a pseudo-terminal against a curl stub.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
sandbox="$(mktemp -d)"
trap 'rm -rf -- "$sandbox"' EXIT
cat > "$sandbox/run.sh" <<'SHELL'
source "$1/agent/enroll.sh"
AGENT_CONFIG_DIR="$2/config"
AGENT_CONFIG_FILE="$AGENT_CONFIG_DIR/agent.conf"
AGENT_PUBLIC_KEY="$AGENT_CONFIG_DIR/agent.pub"
ENROLL_FENCE="$2/fence"
ENROLL_UNIT_PATH="$2/unit"
ENROLL_INSTALL_DIR="$2/installed"
ENROLL_LOCK="$2/lock"
test_dir="$2"
shift 2
# All host mutation is contained in test_dir.
if [[ -f "$test_dir/network" ]]; then
    AGENT_TLS_POLICY_FILE="$test_dir/master-tls.conf"
    AGENT_TLS_TRUST_ROOT="$test_dir"
    AGENT_TLS_TRUSTED_UID="$EUID"
    curl() {
        [[ "$1" == -q ]] || return 1
        shift
        command curl -q --show-error "$@" 2>> "$test_dir/curl-errors"
    }
else
load_transport_policy() {
    [[ "$1" == https://master.test:8444/api/v1/enroll ]] || return 1
    TRANSPORT_CURL_ARGS=(--pinnedpubkey test-pin)
}
curl() {
    (( $# > 0 )) && [[ "$1" == -q && "$*" == *'--pinnedpubkey test-pin'* ]] || return 95
    [[ -f "$ENROLL_FENCE" ]] && grep -qx ENROLLMENT_PENDING=1 "$AGENT_CONFIG_FILE" || return 96
    python3 -c '
import hashlib, json, os, sys
from pathlib import Path
base = Path(sys.argv[1])
body = sys.stdin.buffer.read()
request = json.loads(body)
token = request["payload"]["enrollment_token"].encode()
assert token not in Path("/proc/self/cmdline").read_bytes()
assert token not in Path("/proc/self/environ").read_bytes()
assert request["payload"]["public_key"] == (base/"config/agent.pub").read_text().rstrip("\n")
with (base/"requests").open("a") as attempts:
    attempts.write(hashlib.sha256(body).hexdigest()+"\n")
reply = (base/"reply").read_text()
if reply == "drop" or reply == "drop_then_replay" and len((base/"requests").read_text().splitlines()) == 1:
    sys.exit(52)
if reply == "malformed":
    print("{}\n200")
elif reply == "confirmed" or reply == "drop_then_replay":
    print(json.dumps(dict(status="enrolled", agent_id=request["agent_id"], replayed=reply!="confirmed")))
    print("200")
else:
    print(json.dumps(dict(status="rejected", code=reply)))
    print("409" if reply=="identity_exists" else "403")
' "$test_dir"
}
fi
runuser() {
    shift 3
    printf '%s\n' "$1" >> "$test_dir/agent-commands"
    if [[ "$1" == awk && -f "$test_dir/identity-disappears" ]]; then
        rm -- "$AGENT_CONFIG_FILE"
    fi
    if [[ "$1" == sed && "${2:-}" == -i && -f "$test_dir/config-marker-fails" ]]; then
        return 1
    fi
    "$@"
}
sleep() { :; }
systemctl() {
    printf '%s\n' "$*" >> "$test_dir/systemctl.log"
    [[ ! -f "$test_dir/fail-$1" ]]
}
sync() {
    if [[ -f "$test_dir/fail-package-sync" && "$*" == *"$ENROLL_INSTALL_DIR"* ]]; then
        return 1
    fi
    command sync "$@"
}
if [[ "${1:-}" == test-install-lock ]]; then
    case "$2" in
        missing) exec 9>&- ;;
        wrong) exec 9>"$test_dir/wrong"; flock -n 9 ;;
        unlocked) exec 9>"$ENROLL_LOCK" ;;
        held) exec 9>"$ENROLL_LOCK"; flock -n 9 ;;
    esac
    enroll_require_installer_lock
elif [[ "${1:-}" == test-abandon ]]; then
    shift
    enroll_abandon "$@"
elif [[ "${1:-}" == test-resume ]]; then
    shift
    # Avoid the production root-only entrypoint in the test.
    enroll_identity
    enroll_read_fence
    if [[ "${1:-}" == confirm ]]; then
        enroll_manual_confirmation && enroll_write_fence confirmed
    else
        enroll_send no
    fi
    enroll_read_fence
    enroll_activate
else
    enroll_identity
    enroll_send yes
fi
SHELL
python3 - "$root" "$sandbox" <<'PY'
import base64
import errno
import hashlib
import http.server
import json
import os
from pathlib import Path
import pty
import select
import signal
import ssl
import subprocess
import sys
import threading
import time

root, sandbox = sys.argv[1], Path(sys.argv[2])
token = b"91" * 32
agent_id = "aaaaaaaa-1111-4111-8111-111111111111"
public_key = b"-----BEGIN PUBLIC KEY-----\nlocal-fixture\n-----END PUBLIC KEY-----\n"
cases = 0

def fixture(name, reply):
    run = sandbox / name
    (run / "config").mkdir(parents=True)
    (run / "installed").mkdir()
    (run / "unit").touch()
    (run / "config/agent.conf").write_text(
        f"AGENT_ID={agent_id}\nMASTER_ENDPOINT=https://master.test:8444/api/v1/messages\n"
    )
    (run / "config/agent.key").write_text("existing-private-key")
    (run / "config/agent.pub").write_bytes(public_key)
    (run / "reply").write_text(reply)
    return run

def tty_call(run, *args, prompt=b"Enrollment token:", input_value=token):
    argv = ["bash", str(sandbox / "run.sh"), root, str(run), *args]
    pid, fd = pty.fork()
    if not pid:
        os.execvp(argv[0], argv)
    output = b""
    sent = False
    deadline = time.monotonic() + 15
    try:
        while time.monotonic() < deadline:
            if select.select([fd], [], [], 0.1)[0]:
                try:
                    output += os.read(fd, 4096)
                except OSError as error:
                    if error.errno == errno.EIO:
                        break
                    raise
            if not sent and prompt in output:
                os.write(fd, input_value + b"\n")
                sent = True
        else:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            raise AssertionError("enrollment test took too long")
    finally:
        os.close(fd)
    _, status = os.waitpid(pid, 0)
    assert token not in output, "token leaked into terminal output"
    return os.waitstatus_to_exitcode(status), output

def kept_pending(run):
    assert (run / "fence").read_text().split() == [
        "pending", agent_id, hashlib.sha256(public_key.rstrip(b"\n")).hexdigest()
    ]
    assert "ENROLLMENT_PENDING=1" in (run / "config/agent.conf").read_text()
    assert (run / "config/agent.key").read_text() == "existing-private-key"
    assert (run / "systemctl.log").read_text().splitlines() == [
        "disable --now infraguard-agent.service"
    ]

for rejection in ("session_closed", "invalid_token", "session_expired",
                  "session_failed", "session_claimed", "identity_exists"):
    run = fixture(rejection, rejection)
    rc, output = tty_call(run)
    assert rc != 0 and rejection.encode() in output, (rc, output)
    kept_pending(run)
    assert len((run / "requests").read_text().splitlines()) == 1
    cases += 1

for reply in ("confirmed", "drop_then_replay"):
    run = fixture(reply, reply)
    rc, output = tty_call(run)
    assert rc == 0, output
    assert (run / "fence").read_text().startswith("confirmed ")
    attempts = (run / "requests").read_text().splitlines()
    assert len(attempts) == (1 if reply == "confirmed" else 2) and len(set(attempts)) == 1
    cases += 1

for reply in ("drop", "malformed"):
    run = fixture(reply, reply)
    rc, output = tty_call(run)
    assert rc != 0, output
    kept_pending(run)
    attempts = (run / "requests").read_text().splitlines()
    assert len(attempts) == 4 and len(set(attempts)) == 1
    (run / "reply").write_text("confirmed")
    rc, output = tty_call(run, "test-resume")
    assert rc == 0 and hashlib.sha256(public_key.rstrip(b"\n")).hexdigest()[:16].encode() in output, output
    assert not (run / "fence").exists()
    assert (run / "config/agent.key").read_text() == "existing-private-key"
    assert "enable --now infraguard-agent.service" in (run / "systemctl.log").read_text()
    cases += 1

run = sandbox / "session_closed"
rc, output = tty_call(run, "test-resume", "confirm", prompt=b"to confirm:", input_value=agent_id.encode())
assert rc == 0 and not (run / "fence").exists(), output
cases += 1

run = sandbox / "session_expired"
rc, _ = tty_call(run, "test-abandon", "unexpected-id")
assert rc != 0 and (run / "config/agent.key").exists()
rc, output = tty_call(run, "test-abandon", agent_id, prompt=b"to discard", input_value=f"NOT REGISTERED {agent_id}".encode())
assert rc == 0 and not (run / "config/agent.key").exists() and not (run / "installed").exists(), output
cases += 2

run = fixture("enable-failed", "drop")
assert tty_call(run)[0] != 0
(run / "reply").write_text("confirmed")
(run / "fail-enable").touch()
rc, output = tty_call(run, "test-resume")
assert rc != 0 and b"service activation did not finish" in output, output
assert (run / "fence").read_text().startswith("confirmed ")
assert (run / "config/agent.key").read_text() == "existing-private-key"
assert "ENROLLMENT_PENDING=1" in (run / "config/agent.conf").read_text()
cases += 1

run = fixture("abandon-interrupted", "session_expired")
assert tty_call(run)[0] != 0
(run / "fail-daemon-reload").touch()
operator_confirmation = f"NOT REGISTERED {agent_id}".encode()
assert tty_call(run, "test-abandon", agent_id, prompt=b"to discard", input_value=operator_confirmation)[0] != 0
assert (run / "fence").read_text().startswith("abandoning ")
(run / "config/agent.key").unlink()  # simulate an interruption during deletion
(run / "fail-daemon-reload").unlink()
assert tty_call(run, "test-abandon", agent_id, prompt=b"to discard", input_value=operator_confirmation)[0] == 0
assert not (run / "fence").exists() and not (run / "installed").exists()
cases += 1

run = fixture("no-tty", "confirmed")
completed = subprocess.run(
    ["bash", str(sandbox / "run.sh"), root, str(run)],
    start_new_session=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=10
)
assert completed.returncode != 0 and b"controlling terminal" in completed.stderr
assert not (run / "fence").exists() and not (run / "requests").exists()
cases += 1
run = fixture("lock-check", "confirmed")
for lock in ("missing", "wrong", "unlocked", "held"):
    completed = subprocess.run(
        ["bash", str(sandbox / "run.sh"), root, str(run), "test-install-lock", lock],
        capture_output=True, timeout=10
    )
    assert (completed.returncode == 0) == (lock == "held"), (lock, completed.stderr)
    cases += 1

run = fixture("identity-disappears", "confirmed")
(run / "identity-disappears").touch()
rc, _ = tty_call(run)
assert rc != 0 and not (run / "config/agent.conf").exists()
assert (run / "agent-commands").read_text().splitlines() == ["awk"]
assert not (run / "fence").exists() and not (run / "requests").exists()
cases += 1

run = fixture("package-sync-failed", "confirmed")
(run / "fail-package-sync").touch()
assert tty_call(run)[0] != 0
assert not (run / "fence").exists() and not (run / "requests").exists()
cases += 1

run = fixture("config-marker-fails", "confirmed")
(run / "config-marker-fails").touch()
rc, output = tty_call(run)
assert rc != 0 and b"Preserve this identity" in output
assert (run / "fence").read_text().startswith("pending ")
assert (run / "config/agent.key").read_text() == "existing-private-key"
assert not (run / "requests").exists()
cases += 1

run = fixture("real-tls", "unused")
run.chmod(0o700)
(run / "network").touch()
certificate = run / "master-ca.pem"
key = run / "master-key.pem"
subprocess.run(
    ["openssl", "req", "-x509", "-newkey", "ed25519", "-nodes", "-days", "1",
     "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
     "-keyout", str(key), "-out", str(certificate)],
    check=True, capture_output=True,
)
certificate.chmod(0o600)
pub = subprocess.check_output(["openssl", "x509", "-in", str(certificate), "-pubkey", "-noout"])
spki = subprocess.check_output(["openssl", "pkey", "-pubin", "-outform", "DER"], input=pub)
pin = base64.b64encode(hashlib.sha256(spki).digest()).decode()
(run / "master-tls.conf").write_text(f"ALLOW_PLAIN_HTTP=no\nPIN_SHA256={pin}\n")
(run / "master-tls.conf").chmod(0o600)
requests = []

class Receiver(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        assert self.path == "/api/v1/enroll"
        assert (run / "fence").read_text().startswith("pending ")
        body = self.rfile.read(int(self.headers["Content-Length"]))
        requests.append(body)
        if len(requests) == 1:
            # A lost HTTP response after the request was accepted.
            return
        payload = json.loads(body)
        assert payload["payload"]["enrollment_token"].encode() == token
        response = json.dumps(dict(status="enrolled", agent_id=agent_id, replayed=True)).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)
    def log_message(self, *args):
        pass

with http.server.HTTPServer(("127.0.0.1", 0), Receiver) as receiver:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    receiver.socket = context.wrap_socket(receiver.socket, server_side=True)
    config = run / "config/agent.conf"
    config.write_text(config.read_text().replace("master.test:8444", f"127.0.0.1:{receiver.server_port}"))
    thread = threading.Thread(target=receiver.serve_forever, daemon=True)
    thread.start()
    try:
        rc, output = tty_call(run)
        assert rc == 0 and len(requests) == 2 and requests[0] == requests[1], (rc, output, len(requests), (run / "curl-errors").read_text())
        assert (run / "fence").read_text().startswith("confirmed ")
    finally:
        receiver.shutdown()
        thread.join()
cases += 1
print(f"{cases} enrollment cases passed")
PY
