#!/usr/bin/env python3

from http.server import BaseHTTPRequestHandler, HTTPServer
from diagnostic_storage import DiagnosticStorage
from pathlib import Path
import json
import os
import time
import base64
import fcntl
import subprocess
import tempfile
from contextlib import contextmanager
from uuid import UUID

MASTER_CONFIG_FILE = Path(
    os.environ.get(
        "INFRAGUARD_MASTER_CONFIG_FILE",
        "/etc/infraguard-master/master.conf",
    )
)


def load_master_config():
    config = {}

    if MASTER_CONFIG_FILE.is_file():
        for line in MASTER_CONFIG_FILE.read_text().splitlines():
            line = line.strip()

            if not line or line.startswith("#") or "=" not in line:
                continue

            key, value = line.split("=", 1)
            config[key.strip()] = value.strip()

    return config


MASTER_CONFIG = load_master_config()

MASTER_STATE_DIR = os.environ.get(
    "INFRAGUARD_MASTER_STATE_DIR",
    MASTER_CONFIG.get(
        "MASTER_STATE_DIR",
        "/var/lib/infraguard-master",
    ),
)

MASTER_BIND_ADDRESS = os.environ.get(
    "INFRAGUARD_MASTER_BIND_ADDRESS",
    MASTER_CONFIG.get(
        "MASTER_BIND_ADDRESS",
        "0.0.0.0",
    ),
)

MASTER_PORT = int(
    os.environ.get(
        "INFRAGUARD_MASTER_PORT",
        MASTER_CONFIG.get(
            "MASTER_PORT",
            "8080",
        ),
    )
)

# "errors" (default): log only failed requests, plus a summary of
# accepted ones every REQUEST_SUMMARY_INTERVAL seconds.
# "all": also log every accepted request, for troubleshooting.
MASTER_ACCESS_LOG = os.environ.get(
    "INFRAGUARD_MASTER_ACCESS_LOG",
    MASTER_CONFIG.get("MASTER_ACCESS_LOG", "errors"),
).strip().lower()

REQUEST_SUMMARY_INTERVAL = 600

ENROLLMENT_TOKEN_FILE = Path(MASTER_STATE_DIR) / "enrollment" / "token"
REGISTRY_DIR = Path(MASTER_STATE_DIR) / "registry"
# Shared with master/fleet_liveness.sh, which takes the same lock with
# flock(1) before it reads and rewrites a registry record.
REGISTRY_LOCK_FILE = Path(MASTER_STATE_DIR) / "registry.lock"
REGISTRY_LOCK_TIMEOUT = 10
# Persistent storage for authenticated Agent diagnostics.
# Every result kept 24 hours; status changes kept 7 days.
DIAGNOSTIC_STORAGE = DiagnosticStorage(
    state_dir=MASTER_STATE_DIR,
    history_hours=24,
    change_days=7,
)

TOKEN_LIFETIME = 600

# Bound the Agent status event log; same rule as rotate_event_log() in
# master/events.sh: at 1 MB the file becomes .1, older files move up,
# and .5 is deleted (at most ~6 MB in total).
EVENT_LOG_MAX_BYTES = 1048576
EVENT_LOG_KEEP = 5


def rotate_event_log(log_file):
    """Rotate the event log once it reaches EVENT_LOG_MAX_BYTES.

    Called with the registry lock held, so fleet_liveness.sh never
    appends while a file is being renamed.
    """
    try:
        if log_file.stat().st_size < EVENT_LOG_MAX_BYTES:
            return
    except FileNotFoundError:
        return

    Path(f"{log_file}.{EVENT_LOG_KEEP}").unlink(missing_ok=True)

    for index in range(EVENT_LOG_KEEP - 1, 0, -1):
        older = Path(f"{log_file}.{index}")

        if older.exists():
            os.replace(older, Path(f"{log_file}.{index + 1}"))

    os.replace(log_file, Path(f"{log_file}.1"))


@contextmanager
def registry_lock():
    """Hold the registry lock while a registry record is read and rewritten.

    The receiver (heartbeats, enrollment) and the fleet liveness timer
    both read, change and write back the same registry/<agent_id> file.
    Without a lock, one could overwrite the other's change, for example
    marking an Agent offline seconds after its heartbeat arrived.

    Read access is enough for flock, so the lock file works whether it
    was created by this service or by an administrator running
    fleet_liveness.sh as root. Waits at most REGISTRY_LOCK_TIMEOUT
    seconds so a stuck holder cannot block the receiver forever.
    """
    fd = os.open(REGISTRY_LOCK_FILE, os.O_RDONLY | os.O_CREAT, 0o640)

    try:
        deadline = time.monotonic() + REGISTRY_LOCK_TIMEOUT

        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Registry lock timeout")
                time.sleep(0.05)

        yield

    finally:
        # Closing the descriptor releases the lock.
        os.close(fd)
MAX_CLOCK_SKEW = 300


def read_enrollment_state():
    if not ENROLLMENT_TOKEN_FILE.is_file():
        return None

    state = {}

    for line in ENROLLMENT_TOKEN_FILE.read_text().splitlines():
        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        state[key] = value

    return state


def validate_enrollment_token(token, request_timestamp):
    state = read_enrollment_state()

    if state is None:
        return False, "No enrollment token exists."

    if state.get("consumed") == "true":
        return False, "Enrollment token has already been consumed."

    if token != state.get("token"):
        return False, "Invalid enrollment token."

    try:
        request_timestamp = int(request_timestamp)
        expires_at = int(state["expires_at"])
    except (ValueError, KeyError):
        return False, "Invalid enrollment timestamp."

    current_time = int(time.time())

    if current_time > expires_at:
        return False, "Enrollment token has expired."

    if abs(request_timestamp - current_time) > MAX_CLOCK_SKEW:
        return False, "Enrollment request timestamp is outside allowed clock skew."

    return True, None


def validate_agent_id(agent_id):
    if not isinstance(agent_id, str):
        return False

    parts = agent_id.split("-")

    if len(parts) != 5:
        return False

    lengths = [8, 4, 4, 4, 12]

    return all(
        len(part) == expected
        for part, expected in zip(parts, lengths)
    )


def register_agent(message):
    try:
        with registry_lock():
            return _register_agent_locked(message)
    except (OSError, TimeoutError):
        return False, "Agent registry is busy."


def _register_agent_locked(message):
    agent_id = message["agent_id"]
    payload = message["payload"]

    if not validate_agent_id(agent_id):
        return False, "Invalid Agent ID."

    agent_file = REGISTRY_DIR / agent_id

    if agent_file.exists():
        return False, "Agent is already enrolled."

    REGISTRY_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    registry_data = {
        "agent_id": agent_id,
        "hostname": payload["hostname"],
        "agent_version": payload["agent_version"],
        "public_key": payload["public_key"],
        "enrollment_status": "enrolled",
        "agent_status": "unknown",
        "created_at": message["timestamp"],
        "last_seen": message["timestamp"],
    }

    agent_file.write_text(
        json.dumps(registry_data, indent=2) + "\n"
    )

    os.chmod(agent_file, 0o600)

    return True, None

def verify_message_signature(message):

    agent_id = message.get("agent_id")
    authentication = message.get("authentication")

    if not agent_id:
        return False, "Missing Agent ID."
    # Validate Agent identity before constructing registry paths.
    try:
        if (
            not isinstance(agent_id, str)
            or str(UUID(agent_id)) != agent_id
        ):
            return False, "Invalid Agent ID."
    except (ValueError, TypeError, AttributeError):
        return False, "Invalid Agent ID."
    if not isinstance(authentication, dict):
        return False, "Missing authentication."

    if authentication.get("algorithm") != "Ed25519":
        return False, "Unsupported authentication algorithm."

    signature = authentication.get("signature")

    if not isinstance(signature, str) or not signature:
        return False, "Missing signature."

    agent_file = REGISTRY_DIR / agent_id

    if not agent_file.is_file():
        return False, "Agent is not registered."

    try:
        registry_data = json.loads(
            agent_file.read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return False, "Invalid Agent registry record."

    public_key = registry_data.get("public_key")

    if not isinstance(public_key, str) or not public_key:
        return False, "Agent public key not found."

    payload = message.get("payload")

    if not isinstance(payload, dict):
        return False, "Invalid message payload."

    message_type = message.get("message_type")

    if message_type == "heartbeat":
        required_fields = {
            "hostname",
            "agent_version",
        }

        if not required_fields.issubset(payload):
            return False, "Missing heartbeat fields."

        canonical_message = "|".join(
            [
                str(message.get("protocol_version")),
                str(message.get("message_type")),
                str(message.get("message_id")),
                str(message.get("agent_id")),
                str(message.get("timestamp")),
                str(payload["hostname"]),
                str(payload["agent_version"]),
            ]
        )

    elif message_type == "diagnostic_result":
        result = payload.get("result")

        if not isinstance(result, dict):
            return False, "Missing diagnostic result."

        required_result_fields = {
            "component",
            "timestamp",
            "status",
            "metrics",
        }

        if not required_result_fields.issubset(result):
            return False, "Missing diagnostic result fields."

        if not isinstance(result["metrics"], dict):
            return False, "Invalid diagnostic metrics."

        metrics_json = ",".join(
            f"{json.dumps(str(name), ensure_ascii=True)}:"
            f"{json.dumps(str(result['metrics'][name]), ensure_ascii=True)}"
            for name in sorted(result["metrics"])
        )
        canonical_message = "|".join(
            [
                str(message.get("protocol_version")),
                str(message.get("message_type")),
                str(message.get("message_id")),
                str(message.get("agent_id")),
                str(message.get("timestamp")),
                str(result["component"]),
                str(result["timestamp"]),
                str(result["status"]),
                metrics_json,
            ]
        )

    else:
        return False, "Unsupported message type."

    try:
        signature_bytes = base64.b64decode(
            signature,
            validate=True,
        )
    except Exception:
        return False, "Invalid Base64 signature."

    try:
        with tempfile.TemporaryDirectory() as temp_dir:

            message_file = Path(temp_dir) / "message"
            signature_file = Path(temp_dir) / "signature"
            public_key_file = Path(temp_dir) / "public.pem"

            message_file.write_text(
                canonical_message,
                encoding="utf-8",
            )

            signature_file.write_bytes(signature_bytes)

            public_key_file.write_text(
                public_key,
                encoding="utf-8",
            )

            result = subprocess.run(
                [
                    "openssl",
                    "pkeyutl",
                    "-verify",
                    "-rawin",
                    "-pubin",
                    "-inkey",
                    str(public_key_file),
                    "-in",
                    str(message_file),
                    "-sigfile",
                    str(signature_file),
                ],
                capture_output=True,
                text=True,
                check=False,
            )

    except OSError:
        return False, "Signature verification could not be executed."

    if result.returncode != 0:
        return False, "Invalid message signature."

    return True, None



def handle_diagnostic_result(message):
    """Validate and persist an authenticated Agent diagnostic result."""
    payload = message.get("payload")

    if not isinstance(payload, dict):
        return False, 400, "Invalid diagnostic payload."

    result = payload.get("result")

    if not isinstance(result, dict):
        return False, 400, "Missing diagnostic result."

    required_fields = {
        "component",
        "timestamp",
        "status",
        "metrics",
    }

    if not required_fields.issubset(result):
        return False, 400, "Missing diagnostic result fields."

    if not isinstance(result["metrics"], dict):
        return False, 400, "Invalid diagnostic metrics."

    try:
        DIAGNOSTIC_STORAGE.store(
            agent_id=message["agent_id"],
            message=message,
        )
    except ValueError as error:
        return False, 400, str(error)
    except (OSError, KeyError, TypeError, json.JSONDecodeError):
        return False, 500, "Diagnostic storage failed."

    return True, 200, None


def update_agent_heartbeat(message):
    try:
        with registry_lock():
            return _update_agent_heartbeat_locked(message)
    except (OSError, TimeoutError):
        return False, "Agent registry is busy."


def _update_agent_heartbeat_locked(message):
    agent_id = message["agent_id"]
    agent_file = REGISTRY_DIR / agent_id

    if not agent_file.is_file():
        return False, "Agent is not registered."

    try:
        registry_data = json.loads(
            agent_file.read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return False, "Invalid Agent registry record."

    if registry_data.get("agent_id") != agent_id:
        return False, "Agent registry identity mismatch."

    previous_status = registry_data.get("agent_status", "unknown")
    new_status = "online"

    if previous_status != new_status:
        events_dir = Path(MASTER_STATE_DIR) / "events"
        event_log = events_dir / "agent-status.jsonl"

        try:
            events_dir.mkdir(mode=0o750, parents=True, exist_ok=True)

            event = {
                "event_type": "agent_status_changed",
                "agent_id": agent_id,
                "previous_status": previous_status,
                "new_status": new_status,
                "timestamp": message["timestamp"],
            }

            rotate_event_log(event_log)

            with event_log.open("a", encoding="utf-8") as file:
                json.dump(event, file, separators=(",", ":"))
                file.write("\n")

            os.chmod(event_log, 0o640)

        except OSError:
            return False, "Failed to record Agent status transition."

    registry_data["last_seen"] = message["timestamp"]
    registry_data["agent_status"] = new_status

    temp_file = agent_file.with_suffix(".tmp")

    try:
        temp_file.write_text(
            json.dumps(registry_data, indent=2) + "\n",
            encoding="utf-8",
        )

        os.chmod(temp_file, 0o600)
        os.replace(temp_file, agent_file)

    except OSError:
        try:
            temp_file.unlink(missing_ok=True)
        except OSError:
            pass

        return False, "Failed to update Agent registry."

    return True, None

def consume_enrollment_token():
    state = read_enrollment_state()

    if state is None:
        return False

    state["consumed"] = "true"

    lines = [
        f"token={state['token']}",
        f"created_at={state['created_at']}",
        f"expires_at={state['expires_at']}",
        "consumed=true",
    ]

    ENROLLMENT_TOKEN_FILE.write_text(
        "\n".join(lines) + "\n"
    )

    os.chmod(ENROLLMENT_TOKEN_FILE, 0o600)

    return True


class RequestSummary:
    """Count accepted requests per client address.

    One line every `interval` seconds replaces one access-log line per
    request (about ten a minute for each Agent at test intervals), while
    still showing which Agents are delivering and how much.
    """

    MAX_LISTED_CLIENTS = 10

    def __init__(self, interval, clock=time.monotonic):
        self.interval = interval
        self.clock = clock
        self.started = clock()
        self.counts = {}

    def record(self, client):
        """Count one request; return a summary line when one is due."""
        self.counts[client] = self.counts.get(client, 0) + 1

        now = self.clock()
        elapsed = now - self.started

        if elapsed < self.interval:
            return None

        line = self.format(elapsed)
        self.counts = {}
        self.started = now
        return line

    def format(self, elapsed):
        total = sum(self.counts.values())

        if len(self.counts) <= self.MAX_LISTED_CLIENTS:
            detail = ", ".join(
                f"{client}={count}"
                for client, count in sorted(self.counts.items())
            )
        else:
            detail = f"{len(self.counts)} clients"

        return (
            f"Accepted {total} requests in the last {int(elapsed)}s: "
            f"{detail}"
        )


REQUEST_SUMMARY = RequestSummary(REQUEST_SUMMARY_INTERVAL)


class InfraGuardHandler(BaseHTTPRequestHandler):

    def log_request(self, code="-", size="-"):
        """Log failed requests; count accepted ones for the summary."""
        try:
            status = int(code)
        except (TypeError, ValueError):
            status = 0

        if MASTER_ACCESS_LOG == "all" or not 200 <= status < 300:
            super().log_request(code, size)

        if 200 <= status < 300:
            line = REQUEST_SUMMARY.record(self.client_address[0])

            if line:
                print(line, flush=True)

    def send_json(self, status_code, response):
        body = json.dumps(response).encode("utf-8")

        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()

        self.wfile.write(body)

    def read_json_body(self):
        try:
            content_length = int(
                self.headers.get("Content-Length", 0)
            )
        except ValueError:
            return None

        if content_length <= 0:
            return None

        body = self.rfile.read(content_length)

        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return None

    def do_POST(self):

        if self.path == "/api/v1/messages":
            self.handle_message()
            return

        if self.path == "/api/v1/enroll":
            self.handle_enrollment()
            return

        self.send_json(
            404,
            {"status": "error", "message": "Not found"},
        )

    def handle_message(self):

        message = self.read_json_body()

        if not isinstance(message, dict):
            self.send_json(
                400,
                {
                    "status": "rejected",
                    "reason": "Invalid JSON",
                },
            )
            return

        required_fields = {
            "protocol_version",
            "message_type",
            "message_id",
            "agent_id",
            "timestamp",
            "payload",
            "authentication",
        }

        if not required_fields.issubset(message):
            self.send_json(
                400,
                {
                    "status": "rejected",
                    "reason": "Missing required message fields.",
                },
            )
            return

        if message["protocol_version"] != "1":
            self.send_json(
                400,
                {
                    "status": "rejected",
                    "reason": "Unsupported protocol version.",
                },
            )
            return

        valid, reason = verify_message_signature(message)

        if not valid:
            self.send_json(
                403,
                {
                    "status": "rejected",
                    "reason": reason,
                },
            )
            return

        message_type = message["message_type"]

        if message_type == "heartbeat":
            updated, reason = update_agent_heartbeat(message)

            if not updated:
                self.send_json(
                    500,
                    {
                        "status": "error",
                        "reason": reason,
                    },
                )
                return


        elif message_type == "diagnostic_result":
            accepted, status_code, reason = handle_diagnostic_result(message)

            if not accepted:
                self.send_json(
                    status_code,
                    {
                        "status": "rejected" if status_code == 400 else "error",
                        "reason": reason,
                    },
                )
                return

        self.send_json(
            200,
            {
                "status": "accepted",
                "authenticated": True,
                "agent_id": message["agent_id"],
                "message_type": message_type,
            },
        )

    def handle_enrollment(self):

        message = self.read_json_body()

        if message is None:
            self.send_json(
                400,
                {
                    "status": "rejected",
                    "reason": "Invalid JSON",
                },
            )
            return

        required_fields = {
            "protocol_version",
            "message_type",
            "message_id",
            "agent_id",
            "timestamp",
            "payload",
        }

        if not required_fields.issubset(message):
            self.send_json(
                400,
                {
                    "status": "rejected",
                    "reason": "Missing required message fields.",
                },
            )
            return

        if message["protocol_version"] != "1":
            self.send_json(
                400,
                {
                    "status": "rejected",
                    "reason": "Unsupported protocol version.",
                },
            )
            return

        if message["message_type"] != "enrollment_request":
            self.send_json(
                400,
                {
                    "status": "rejected",
                    "reason": "Invalid message type.",
                },
            )
            return

        payload = message["payload"]

        required_payload_fields = {
            "hostname",
            "agent_version",
            "public_key",
            "enrollment_token",
        }

        if not required_payload_fields.issubset(payload):
            self.send_json(
                400,
                {
                    "status": "rejected",
                    "reason": "Missing enrollment fields.",
                },
            )
            return

        valid, reason = validate_enrollment_token(
            payload["enrollment_token"],
            message["timestamp"],
        )

        if not valid:
            self.send_json(
                403,
                {
                    "status": "rejected",
                    "reason": reason,
                },
            )
            return

        registered, reason = register_agent(message)

        if not registered:
            self.send_json(
                409,
                {
                    "status": "rejected",
                    "reason": reason,
                },
            )
            return

        consume_enrollment_token()

        # Audit line only. The request itself is never logged because it
        # carries the enrollment token; the Agent ID was validated by
        # register_agent(), so it is safe to print.
        print(f"Agent enrolled: {message['agent_id']}", flush=True)

        self.send_json(
            200,
            {
                "status": "enrolled",
                "agent_id": message["agent_id"],
            },
        )


if __name__ == "__main__":

    server = HTTPServer(
        (MASTER_BIND_ADDRESS, MASTER_PORT),
        InfraGuardHandler,
    )

    print(
        "InfraGuard Master listening "
        f"on {MASTER_BIND_ADDRESS}:{MASTER_PORT}"
    )

    server.serve_forever()
