#!/usr/bin/env python3

from http.server import BaseHTTPRequestHandler, HTTPServer
from diagnostic_storage import DiagnosticStorage, SequenceRejected
import domain_bridge
import tls_config
import enrollment_sessions
from pathlib import Path
import json
import os
import selectors
import ssl
import sys
import time
import base64
import calendar
import fcntl
import hmac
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

REGISTRY_DIR = Path(MASTER_STATE_DIR) / "registry"
# Shared with master/fleet_liveness.py, which takes the same lock
# before it reads and rewrites a registry record.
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

# Bound the Agent status event log (also written by fleet_liveness.py
# through append_event): at 1 MB the file becomes .1, older files move
# up, and .5 is deleted (at most ~6 MB in total).
EVENT_LOG_MAX_BYTES = 1048576
EVENT_LOG_KEEP = 5


def rotate_event_log(log_file):
    """Rotate the event log once it reaches EVENT_LOG_MAX_BYTES.

    Called with the registry lock held, so fleet_liveness.py never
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

# Protocol 2 adds a signed, per-Agent increasing `sequence` to diagnostic
# results (Agent 0.3.11 and later). The sequence, not the message age,
# is then the replay protection, so a result the Agent kept while the
# Master was unreachable can be accepted up to MAX_DELAYED_AGE late.
# Heartbeats stay on protocol 1: a late heartbeat says nothing about
# whether the Agent is alive now.
SEQUENCED_PROTOCOL_VERSION = "2"
MAX_DELAYED_AGE = 86400
MAX_SEQUENCE = 2**63 - 1

# Largest request body accepted. A diagnostic message is a few KB; the
# limit stops one request from making the Master allocate whatever
# Content-Length claims.
MAX_BODY_BYTES = 65536

# Seconds a client may take to send its request. The receiver handles
# one request at a time, so without this a client that never finishes
# its body would block every Agent.
REQUEST_TIMEOUT = 15

# Returned by read_json_body() when it has already sent the error reply.
BODY_REJECTED = object()


def utc_now_iso():
    """Current Master time as 2026-11-17T08:00:00Z."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def parse_message_timestamp(value):
    """Return epoch seconds for a 2026-11-17T08:00:00Z timestamp, or None."""
    if not isinstance(value, str):
        return None

    try:
        return calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None


def message_age(value):
    """Seconds since a message timestamp (negative if in the future), or None.

    The age bounds replay for protocol 1: a captured message stops being
    accepted after MAX_CLOCK_SKEW seconds. Inside that window, duplicates
    are caught by message ID (diagnostics) or by requiring each heartbeat
    to be newer than the last one accepted (heartbeats).
    """
    message_time = parse_message_timestamp(value)

    if message_time is None:
        return None

    return time.time() - message_time


def parse_sequence(value):
    """Sequence as an int, or None unless a decimal string 1..2^63-1."""
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        return None

    if len(value) > 19 or value.startswith("0"):
        return None

    sequence = int(value)

    return sequence if sequence <= MAX_SEQUENCE else None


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


def _register_agent_locked(message, onboarding_session=None):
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
        # Master time, ISO like every other timestamp. The enrollment
        # request carries epoch seconds, which liveness cannot parse.
        "created_at": utc_now_iso(),
        "last_seen": utc_now_iso(),
    }

    if onboarding_session is not None:
        registry_data["onboarding_session"] = onboarding_session

    if not publish_new_record(agent_file, registry_data):
        return False, "Agent is already enrolled."

    return True, None


def publish_new_record(agent_file, record):
    """Create a registry record atomically; False if one already exists.

    Readers (the operator API, fleet liveness) never see a partial file:
    the record is written to a temporary file in the same directory,
    owner-only (0600) from creation, flushed to disk, and only then
    published with a hard link, which either creates the final name with
    the complete content or fails because the name exists. Unlike a
    rename, a link never replaces an existing record, so an Agent ID
    that is already enrolled stays as it was even if the caller's
    existence check was wrong. The temporary name starts with a dot and
    is not an Agent ID, so every registry reader ignores it, and it is
    removed whether publication succeeds or fails. Called while holding
    the registry lock.

    A successful link is the commit point: from then on the Agent is
    enrolled, so a later failure (removing the temporary name, the
    directory sync) is logged and never turns the result into an error.
    Otherwise the receiver would answer "busy", keep the token
    unconsumed, and the Agent's retry would be refused as a duplicate.
    Before the link, an OSError (a full disk, for example) propagates
    unchanged after cleanup, leaving no record.
    """
    data = (json.dumps(record, indent=2) + "\n").encode("utf-8")
    fd, temp_name = tempfile.mkstemp(prefix=".enroll-", dir=agent_file.parent)

    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())

        try:
            os.link(temp_name, agent_file)
            published = True
        except FileExistsError:
            published = False
    except BaseException:
        # Before publication: no record exists. Remove the temporary
        # name; a failure doing so must not hide the original error.
        _remove_enrollment_temp(temp_name, agent_file.name, "was not enrolled")
        raise

    # After this point the outcome is decided: `published`.
    _remove_enrollment_temp(
        temp_name,
        agent_file.name,
        "was enrolled" if published else "was already enrolled",
    )

    if published:
        # Make the new directory entry durable too (best effort: the
        # record is already complete and visible).
        try:
            directory = os.open(agent_file.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError:
            pass

    return published


def _remove_enrollment_temp(temp_name, agent_id, outcome):
    """Remove an enrollment's temporary name. A failure is logged with the
    Agent ID, the temporary file's name and the error only: never the
    record's contents or the enrollment token. A leftover `.enroll-*`
    file is ignored by every registry reader and can be deleted by hand."""
    try:
        os.unlink(temp_name)
    except FileNotFoundError:
        pass
    except OSError as failure:
        print(
            f"WARNING: Agent {agent_id} {outcome}, but its temporary file "
            f"{os.path.basename(temp_name)} could not be removed: "
            f"{failure.strerror or failure.__class__.__name__}.",
            flush=True,
        )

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
        # Protocol 2 signs the sequence too, so it cannot be changed or
        # removed in transit.
        sequence_fields = (
            [str(message.get("sequence"))]
            if message.get("protocol_version") == SEQUENCED_PROTOCOL_VERSION
            else []
        )
        canonical_message = "|".join(
            [
                str(message.get("protocol_version")),
                str(message.get("message_type")),
                str(message.get("message_id")),
                str(message.get("agent_id")),
                str(message.get("timestamp")),
                *sequence_fields,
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



def handle_diagnostic_result(message, sequence=None, delayed=False):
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
            sequence=sequence,
            delayed=delayed,
        )
    except SequenceRejected as error:
        return False, 409, str(error)
    except ValueError as error:
        return False, 400, str(error)
    except (OSError, KeyError, TypeError, json.JSONDecodeError):
        return False, 500, "Diagnostic storage failed."

    return True, 200, None


def append_event(event):
    """Append one event to the Agent event log (rotated at 1 MB).

    Called with the registry lock held. Raises OSError on failure.
    """
    events_dir = Path(MASTER_STATE_DIR) / "events"
    event_log = events_dir / "agent-status.jsonl"

    events_dir.mkdir(mode=0o750, parents=True, exist_ok=True)
    rotate_event_log(event_log)

    with event_log.open("a", encoding="utf-8") as file:
        json.dump(event, file, separators=(",", ":"))
        file.write("\n")

    os.chmod(event_log, 0o640)


def plausible_detail(value, max_length):
    """True for a non-empty string of printable ASCII up to max_length."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= max_length
        and value.isascii()
        and value.isprintable()
    )


# Registry fields refreshed from every accepted heartbeat, with their
# maximum length (253 is the DNS limit for a host name).
AGENT_DETAIL_LIMITS = {
    "hostname": 253,
    "agent_version": 64,
}


def update_agent_details(registry_data, payload, received_at):
    """Refresh hostname and agent_version from a heartbeat payload.

    The registry used to keep the values from enrollment forever, so an
    upgraded Agent still showed its first version (finding 24). Values
    that look wrong are ignored rather than stored; the heartbeat itself
    is still accepted, because liveness must not depend on them.
    Returns the changes made, as {field: {"previous": ..., "new": ...}}.
    """
    changes = {}

    for field, max_length in AGENT_DETAIL_LIMITS.items():
        new_value = payload.get(field) if isinstance(payload, dict) else None

        if not plausible_detail(new_value, max_length):
            continue

        if registry_data.get(field) != new_value:
            changes[field] = {
                "previous": registry_data.get(field),
                "new": new_value,
            }
            registry_data[field] = new_value

    if changes:
        registry_data["details_updated_at"] = received_at

    return changes


def update_agent_heartbeat(message):
    """Record a heartbeat. Returns (accepted, http_status, reason)."""
    try:
        with registry_lock():
            result = _update_agent_heartbeat_locked(message)
        if result[0]:
            record_first_heartbeat(message)
        return result
    except (OSError, TimeoutError):
        return False, 500, "Agent registry is busy."


def record_first_heartbeat(message):
    # Registry lock is released before enrollment lock: never invert lock order.
    try:
        agent = json.loads((REGISTRY_DIR / message["agent_id"]).read_text(encoding="utf-8"))
        session_id = agent.get("onboarding_session")
        if not enrollment_sessions.valid_uuid(session_id):
            return
        store = enrollment_sessions.SessionStore(MASTER_STATE_DIR, REGISTRY_DIR)
        with store.locked(timeout=1):
            records = store.reconcile()
            record = next((r for r in records if r["session_id"] == session_id), None)
            if record and record["state"] == "enrolled" and store.matching_registry(record):
                record["first_heartbeat"] = {"received_at": utc_now_iso(), "message_timestamp": message["timestamp"]}
                record["state"] = "reporting"
                store.write(record)
    except Exception:
        print("Enrollment heartbeat evidence unavailable", file=sys.stderr, flush=True)


def _update_agent_heartbeat_locked(message):
    agent_id = message["agent_id"]
    agent_file = REGISTRY_DIR / agent_id

    if not agent_file.is_file():
        return False, 500, "Agent is not registered."

    try:
        registry_data = json.loads(
            agent_file.read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return False, 500, "Invalid Agent registry record."

    if registry_data.get("agent_id") != agent_id:
        return False, 500, "Agent registry identity mismatch."

    # Each heartbeat must be newer than the last one accepted. A copy of
    # a heartbeat (or an older one) inside the 5-minute timestamp window
    # would otherwise make a dead Agent look alive.
    heartbeat_time = parse_message_timestamp(message["timestamp"])
    last_heartbeat_time = parse_message_timestamp(
        registry_data.get("last_heartbeat_timestamp")
    )

    if (
        last_heartbeat_time is not None
        and heartbeat_time <= last_heartbeat_time
    ):
        return False, 409, "Replayed or out-of-order heartbeat."

    # Liveness is judged by the Master's clock. Using the Agent's own
    # timestamp would make an Agent whose clock runs a few minutes
    # behind look stale while it is delivering normally.
    received_at = utc_now_iso()

    previous_status = registry_data.get("agent_status", "unknown")
    new_status = "online"

    detail_changes = update_agent_details(
        registry_data, message.get("payload"), received_at
    )

    try:
        if previous_status != new_status:
            append_event({
                "event_type": "agent_status_changed",
                "agent_id": agent_id,
                "previous_status": previous_status,
                "new_status": new_status,
                "timestamp": received_at,
            })

        # An audit trail of upgrades and renames, e.g. 0.3.0 -> 0.3.7.
        if detail_changes:
            append_event({
                "event_type": "agent_details_changed",
                "agent_id": agent_id,
                "changes": detail_changes,
                "timestamp": received_at,
            })

    except OSError:
        return False, 500, "Failed to record Agent event."

    registry_data["last_seen"] = received_at
    registry_data["last_heartbeat_timestamp"] = message["timestamp"]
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

        return False, 500, "Failed to update Agent registry."

    return True, 200, None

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

    # Socket timeout for reading a request (StreamRequestHandler).
    timeout = REQUEST_TIMEOUT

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

    def read_json_body(self, max_bytes=MAX_BODY_BYTES):
        """Return the parsed JSON body (None if it is not valid JSON).

        Returns BODY_REJECTED after replying 400/413 itself when the
        declared size is missing, invalid or too large.

        The body is only read once its declared size is known to be
        within max_bytes (MAX_BODY_BYTES unless a route allows more).
        """
        try:
            content_length = int(
                self.headers.get("Content-Length", 0)
            )
        except ValueError:
            content_length = -1

        if content_length > max_bytes:
            # Do not read the body; close the connection after replying.
            self.close_connection = True
            self.send_json(
                413,
                {
                    "status": "rejected",
                    "reason": f"Request body larger than {max_bytes} bytes.",
                },
            )
            return BODY_REJECTED

        if content_length <= 0:
            self.send_json(
                400,
                {
                    "status": "rejected",
                    "reason": "Missing or invalid Content-Length.",
                },
            )
            return BODY_REJECTED

        try:
            body = self.rfile.read(content_length)
        except (TimeoutError, OSError):
            # The client stopped sending before the declared length
            # (REQUEST_TIMEOUT). Log one line instead of a traceback and
            # drop the connection; nothing is replied.
            self.close_connection = True
            self.log_error(
                "Request body not received within %ss; connection closed.",
                REQUEST_TIMEOUT,
            )
            return BODY_REJECTED

        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return None

    def do_GET(self):
        # Liveness check for the alerting service (Master 0.4.0): proves
        # the receiver accepts and answers requests. It returns no data,
        # so it needs no authentication.
        if self.path == "/api/v1/health":
            self.send_json(200, {"status": "ok"})
            return

        self.send_json(
            404,
            {"status": "error", "message": "Not found"},
        )

    def do_POST(self):

        if self.path == "/api/v1/messages":
            self.handle_message()
            return

        if self.path == "/api/v1/enroll":
            self.handle_enrollment()
            return

        if self.path == "/api/v1/domain-results":
            self.handle_domain_results()
            return

        self.send_json(
            404,
            {"status": "error", "message": "Not found"},
        )

    def handle_message(self):

        message = self.read_json_body()

        if message is BODY_REJECTED:
            return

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

        sequenced = (
            message["protocol_version"] == SEQUENCED_PROTOCOL_VERSION
            and message["message_type"] == "diagnostic_result"
        )

        if message["protocol_version"] != "1" and not sequenced:
            self.send_json(
                400,
                {
                    "status": "rejected",
                    "reason": "Unsupported protocol version.",
                },
            )
            return

        sequence = parse_sequence(message.get("sequence")) if sequenced else None

        if sequenced and sequence is None:
            self.send_json(
                400,
                {
                    "status": "rejected",
                    "reason": "Missing or invalid message sequence.",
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

        # Checked after the signature, so the timestamp is the Agent's
        # own signed value, not something added in transit. A sequenced
        # diagnostic may be up to MAX_DELAYED_AGE old (kept by the Agent
        # while the Master was unreachable); never more than
        # MAX_CLOCK_SKEW in the future.
        age = message_age(message["timestamp"])
        max_age = MAX_DELAYED_AGE if sequenced else MAX_CLOCK_SKEW

        if age is None or not -MAX_CLOCK_SKEW <= age <= max_age:
            self.send_json(
                400,
                {
                    "status": "rejected",
                    "reason": (
                        "Message timestamp missing, malformed or outside "
                        "the accepted window of the Master clock "
                        f"({MAX_CLOCK_SKEW} s ahead, {max_age} s behind)."
                    ),
                },
            )
            return

        delayed = age > MAX_CLOCK_SKEW

        message_type = message["message_type"]

        if message_type == "heartbeat":
            updated, status_code, reason = update_agent_heartbeat(message)

            if not updated:
                self.send_json(
                    status_code,
                    {
                        "status": "rejected" if status_code == 409 else "error",
                        "reason": reason,
                    },
                )
                return


        elif message_type == "diagnostic_result":
            accepted, status_code, reason = handle_diagnostic_result(
                message,
                sequence=sequence,
                delayed=delayed,
            )

            if not accepted:
                self.send_json(
                    status_code,
                    {
                        "status": "rejected" if status_code in (400, 409) else "error",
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

    def handle_domain_results(self):
        """Domain probe observations (docs/architecture/domain-master.md).

        Authentication, validation and the backend call are in
        domain_bridge; this method only reads the body and replies.
        """
        body = self.read_json_body(max_bytes=domain_bridge.MAX_BODY_BYTES)

        if body is BODY_REJECTED:
            return

        if body is None:
            self.send_json(400, {"status": "rejected", "reason": "Invalid JSON"})
            return

        status, response = domain_bridge.ingest(body, MASTER_STATE_DIR)
        self.send_json(status, response)

    def enrollment_is_tls(self):
        return isinstance(self.connection, ssl.SSLSocket)

    def handle_enrollment(self):
        if not self.enrollment_is_tls():
            # Refuse before reading or processing an enrollment credential.
            self.close_connection = True
            self.send_json(403, {"status": "rejected", "code": "tls_required"})
            return

        message = self.read_json_body()

        if message is BODY_REJECTED:
            return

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

        if not isinstance(payload, dict) or not required_payload_fields.issubset(payload):
            self.send_json(
                400,
                {
                    "status": "rejected",
                    "reason": "Missing enrollment fields.",
                },
            )
            return

        status, response = process_enrollment(message)
        self.send_json(status, response)


def process_enrollment(message):
    """Claim, publish and commit while holding the enrollment lock."""
    payload = message["payload"]
    token = payload.get("enrollment_token")
    agent_id = message.get("agent_id")
    key = payload.get("public_key")
    if (not isinstance(token, str) or not isinstance(key, str)
            or not enrollment_sessions.valid_uuid(agent_id)
            or not isinstance(payload.get("hostname"), str)
            or not isinstance(payload.get("agent_version"), str)):
        safe_agent = agent_id if enrollment_sessions.valid_uuid(agent_id) else "unknown"
        print(f"Enrollment rejected: session=unknown agent={safe_agent} code=invalid_token", flush=True)
        return 403, {"status": "rejected", "code": "invalid_token"}
    try:
        timestamp = int(message["timestamp"])
        if abs(timestamp - time.time()) > MAX_CLOCK_SKEW:
            print(f"Enrollment rejected: session=unknown agent={agent_id} code=invalid_timestamp", flush=True)
            return 403, {"status": "rejected", "code": "invalid_timestamp"}
    except (TypeError, ValueError, OverflowError):
        print(f"Enrollment rejected: session=unknown agent={agent_id} code=invalid_timestamp", flush=True)
        return 403, {"status": "rejected", "code": "invalid_timestamp"}
    store = enrollment_sessions.SessionStore(MASTER_STATE_DIR, REGISTRY_DIR)
    try:
        with store.locked():
            records = store.reconcile()
            token_hash = enrollment_sessions.digest(token)
            record = next((r for r in records if hmac.compare_digest(r["token_sha256"], token_hash)), None)
            if record is None:
                print(f"Enrollment rejected: session=unknown agent={agent_id} code=invalid_token", flush=True)
                return 403, {"status": "rejected", "code": "invalid_token"}
            now = time.time()
            state = record["state"]
            claim = record.get("claim") or {}
            same = (claim.get("agent_id") == agent_id and hmac.compare_digest(
                claim.get("public_key_sha256", ""), enrollment_sessions.digest(key)))
            if state in ("enrolled", "reporting"):
                if same and now <= record["replay_until"]:
                    if not store.matching_registry(record):
                        raise OSError("Committed registry identity unavailable")
                    print(f"Enrollment replay: session={record['session_id']} agent={agent_id} code=replayed", flush=True)
                    return 200, {"status": "enrolled", "agent_id": agent_id, "replayed": True}
                code = "session_closed"
            elif state not in ("issued", "claimed"):
                code = {"expired": "session_expired", "cancelled": "session_cancelled",
                        "replaced": "session_replaced", "failed": "session_failed"}[state]
            elif state == "claimed" and not same:
                code = "session_claimed"
            else:
                if state == "issued":
                    # Establish the registry before persisting the first claim.
                    # Once claimed, an absent registry is ambiguous and must
                    # never be recreated during recovery.
                    with registry_lock():
                        if not REGISTRY_DIR.exists():
                            if any(r["state"] in ("claimed", "enrolled", "reporting") for r in records):
                                raise OSError("Registry disappeared after enrollment")
                            REGISTRY_DIR.mkdir(mode=0o750)
                        # Also sync an existing directory entry: an earlier
                        # mkdir may have succeeded despite a failed sync.
                        enrollment_sessions._sync_dir(REGISTRY_DIR.parent)
                    record.update(state="claimed", claim={"agent_id": agent_id,
                        "public_key_sha256": enrollment_sessions.digest(key),
                        "hostname": payload["hostname"], "agent_version": payload["agent_version"],
                        "claimed_at": now})
                    store.write(record)
                with registry_lock():
                    agent_file = REGISTRY_DIR / agent_id
                    if not store.matching_registry(record):
                        if agent_file.exists():
                            store.fail(record, "identity_exists", now)
                            enrollment_sessions._remove(store.root / "active")
                            print(f"Enrollment rejected: session={record['session_id']} agent={agent_id} code=identity_exists", flush=True)
                            return 409, {"status": "rejected", "code": "identity_exists"}
                        registered, reason = _register_agent_locked(message, record["session_id"])
                        if not registered:
                            raise OSError("Registry publication failed")
                    # A linked registry name can be visible but not yet durable.
                    # Sync even on recovery before the session can be committed.
                    enrollment_sessions._sync_dir(REGISTRY_DIR)
                store.commit(record, now)
                print(f"Enrollment committed: session={record['session_id']} agent={agent_id} code=enrolled", flush=True)
                return 200, {"status": "enrolled", "agent_id": agent_id}
            print(f"Enrollment rejected: session={record['session_id']} agent={agent_id} code={code}", flush=True)
            return 403, {"status": "rejected", "code": code}
    except (OSError, TimeoutError, ValueError):
        print(f"Enrollment unavailable: session=unknown agent={agent_id} code=busy", flush=True)
        return 503, {"status": "rejected", "code": "busy"}



def build_servers():
    """The receiver's listeners (tls_config.plan_listeners); raises
    tls_config.TLSConfigError when the configuration is refused."""
    listeners = tls_config.plan_listeners(
        tls_config.settings(MASTER_CONFIG), MASTER_PORT)
    servers = []

    try:
        for scheme, port, context, summary in listeners:
            if context is None:
                server = HTTPServer((MASTER_BIND_ADDRESS, port), InfraGuardHandler)
                note = "plain HTTP: lab or migration only (MASTER_PLAIN_HTTP=yes)"
            else:
                server = tls_config.TLSHTTPServer(
                    (MASTER_BIND_ADDRESS, port), InfraGuardHandler, context)
                note = ("TLS 1.2+, certificate names "
                        f"{', '.join(summary['names'])}, valid until {summary['not_after']}")
            servers.append(server)
            print(f"InfraGuard Master listening on {scheme}://{MASTER_BIND_ADDRESS}:{port} ({note})",
                  flush=True)
    except OSError:
        for server in servers:
            server.server_close()
        raise

    return servers


def serve(servers):
    """Serve every listener from one thread, one request at a time, as
    before: the receiver's handlers assume they never run concurrently."""
    with selectors.DefaultSelector() as selector:
        for server in servers:
            server.timeout = 0
            selector.register(server, selectors.EVENT_READ)

        while True:
            for key, _ in selector.select():
                key.fileobj.handle_request()


if __name__ == "__main__":

    try:
        with enrollment_sessions.SessionStore(MASTER_STATE_DIR, REGISTRY_DIR).locked() as store:
            store.reconcile()
        listening = build_servers()
    except (tls_config.TLSConfigError, OSError, TimeoutError) as error:
        print(f"ERROR: {error}", file=sys.stderr, flush=True)
        sys.exit(2)

    serve(listening)
