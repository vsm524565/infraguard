"""Domain monitoring bridge on the Master. Design: docs/architecture/domain-master.md.

Python owns the network side: it authenticates probe submissions,
validates them against the observation contract, and calls the fixed
Bash entry points in master/domain-backend.sh with structured input. It
never writes domain state itself.

- ingest(body, state_dir): POST /api/v1/domain-results (receiver.py).
- list_domains(state_dir), get_domain(state_dir, domain): the read-only
  operator routes GET /api/v1/operator/domains and /domains/<domain>,
  mounted on the operator socket by operator_api.py.

A submission is a JSON object:

    {"protocol": "infraguard.domain-results/1",
     "probe_id": "local-1",
     "timestamp": "2026-11-25T10:00:21Z",
     "document": "<the observation document, as a JSON string>",
     "signature": {"algorithm": "Ed25519", "value": "<base64>"}}

The probe signs  infraguard.domain-results/1|PROBE_ID|TIMESTAMP|DOCUMENT
with its Ed25519 key, the same openssl method as Agent messages. The
document stays a string so the Master verifies exactly the bytes signed.
"""

import base64
import binascii
import calendar
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import domain_contract
import operator_view

PROTOCOL = "infraguard.domain-results/1"
MAX_BODY_BYTES = 262144          # the receiver refuses larger bodies (413)
MAX_CLOCK_SKEW = 300             # signed timestamp must be this fresh
BACKEND_TIMEOUT = 10
BACKEND = Path(__file__).resolve().parent / "domain-backend.sh"

PROBE_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
DOMAIN_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.com")
SUBMISSION_KEYS = {"protocol", "probe_id", "timestamp", "document", "signature"}


def _reject(status, reason, **extra):
    return status, {"status": "rejected", "reason": reason, **extra}


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        return calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None


def canonical(probe_id, timestamp, document):
    return f"{PROTOCOL}|{probe_id}|{timestamp}|{document}"


def load_probe(state_dir, probe_id):
    """The registered probe record, or None (unknown, disabled or unreadable)."""
    path = Path(state_dir) / "domain" / "probes" / f"{probe_id}.json"
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(record, dict) or record.get("probe_id") != probe_id
            or record.get("enabled") is not True
            or not isinstance(record.get("public_key"), str)
            or not isinstance(record.get("domains"), list)):
        return None
    return record


def verify_signature(public_key, message, signature):
    """True when signature (bytes) is the Ed25519 signature of message (str)."""
    with tempfile.TemporaryDirectory() as temp:
        temp = Path(temp)
        (temp / "message").write_text(message, encoding="utf-8")
        (temp / "signature").write_bytes(signature)
        (temp / "public.pem").write_text(public_key, encoding="utf-8")
        try:
            result = subprocess.run(
                ["openssl", "pkeyutl", "-verify", "-rawin", "-pubin",
                 "-inkey", str(temp / "public.pem"), "-in", str(temp / "message"),
                 "-sigfile", str(temp / "signature")],
                capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return False
    return result.returncode == 0


def _backend(state_dir, *args, stdin=None):
    """Run a fixed backend command; (exit status, parsed JSON or None, stderr).
    Used for the receiver's apply; reads use _read_backend()."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C",
           "INFRAGUARD_MASTER_STATE_DIR": str(state_dir)}
    try:
        result = subprocess.run([str(BACKEND), *args], input=stdin, capture_output=True,
                                text=True, env=env, timeout=BACKEND_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return 1, None, str(error)
    try:
        output = json.loads(result.stdout) if result.returncode == 0 else None
    except ValueError:
        return 1, None, "backend printed invalid JSON"
    return result.returncode, output, result.stderr.strip()[:300]


def _stop_group(process):
    """SIGKILL a read's whole process group (bash and any jq, find or sort
    it started), then collect it. A child left running would keep holding
    the shared domain lock (inherited descriptor) and block the
    receiver's writes."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _read_backend(state_dir, *args):
    """Run a read command (list, show) like _backend(), isolated.

    Each read gets its own process group, so a timeout stops every
    process it started, and its own scratch directory as TMPDIR, removed
    here whatever happened to the backend (its EXIT trap does not run
    when it is killed). Under the operator service that directory is
    inside the service's private /tmp. A scratch directory that cannot be
    created is a backend failure (503), like any other.

    Only reads: apply keeps _backend(). Killing an apply part-way through
    its persistent writes is a different question (its staging directory
    and partial history), not answered by this release."""
    try:
        scratch = tempfile.mkdtemp(prefix="infraguard-domain-")
    except OSError as error:
        return 1, None, f"cannot create a scratch directory: {error}"
    try:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C",
               "INFRAGUARD_MASTER_STATE_DIR": str(state_dir), "TMPDIR": scratch}
        try:
            process = subprocess.Popen(
                [str(BACKEND), *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, env=env, start_new_session=True)
        except OSError as error:
            return 1, None, str(error)
        try:
            stdout, stderr = process.communicate(timeout=BACKEND_TIMEOUT)
        except subprocess.TimeoutExpired:
            _stop_group(process)
            return 1, None, f"backend timed out after {BACKEND_TIMEOUT} s"
        except BaseException:
            _stop_group(process)
            raise
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    try:
        output = json.loads(stdout) if process.returncode == 0 else None
    except ValueError:
        return 1, None, "backend printed invalid JSON"
    return process.returncode, output, stderr.strip()[:300]


def ingest(body, state_dir, now=None):
    """Handle one parsed submission body. Returns (HTTP status, response)."""
    now = int(time.time() if now is None else now)
    if not isinstance(body, dict) or set(body) != SUBMISSION_KEYS:
        return _reject(400, "Submission must have exactly: " + ", ".join(sorted(SUBMISSION_KEYS)))
    if body["protocol"] != PROTOCOL:
        return _reject(400, "Unsupported submission protocol.")
    probe_id, stamp, document = body["probe_id"], body["timestamp"], body["document"]
    if not isinstance(probe_id, str) or not PROBE_ID_RE.fullmatch(probe_id):
        return _reject(400, "Invalid probe ID.")
    if not isinstance(document, str) or not document:
        return _reject(400, "Document must be a JSON string.")
    signature = body["signature"]
    if (not isinstance(signature, dict) or signature.get("algorithm") != "Ed25519"
            or not isinstance(signature.get("value"), str)):
        return _reject(400, "Signature must be Ed25519 with a base64 value.")
    try:
        signature_bytes = base64.b64decode(signature["value"], validate=True)
    except (binascii.Error, ValueError):
        return _reject(400, "Signature is not base64.")

    # The timestamp is checked before the signature: it is cheap, and it
    # does not depend on the probe, so it reveals nothing about which probe
    # IDs exist. Only a fresh request reaches the openssl verification.
    signed_at = _timestamp(stamp)
    if signed_at is None or abs(now - signed_at) > MAX_CLOCK_SKEW:
        return _reject(403, f"Submission timestamp is more than {MAX_CLOCK_SKEW} s from the Master clock.")

    # Authentication. The same 403 reason for every failure, so the reply
    # does not tell a caller which probe IDs exist.
    probe = load_probe(state_dir, probe_id)
    if probe is None or not verify_signature(probe["public_key"],
                                             canonical(probe_id, stamp, document),
                                             signature_bytes):
        return _reject(403, "Probe authentication failed.")

    try:
        parsed = json.loads(document)
    except ValueError:
        return _reject(400, "Document is not valid JSON.")
    problems = domain_contract.validate(parsed)
    if problems:
        return _reject(400, "Document does not match the observation contract.",
                       problems=problems[:20])
    if parsed["domain"] not in probe["domains"]:
        return _reject(403, f"Probe {probe_id} is not assigned to {parsed['domain']}.")

    code, result, error = _backend(state_dir, "apply", stdin=json.dumps(
        {"probe_id": probe_id, "received_at": now, "document": parsed}))
    if code == 2:
        return _reject(400, f"Document refused by the domain backend: {error}")
    if code != 0 or result is None:
        return 503, {"status": "error", "reason": "Domain state is unavailable; retry later."}
    status = {"applied": "accepted", "duplicate": "duplicate", "too_old": "ignored"}[result["result"]]
    return 200, {"status": status, "probe_id": probe_id, **{
        k: result.get(k) for k in ("domain", "slot", "checks", "late_checks", "primary_status")}}


# --------------------------------------------------------------- reads

def _api(status, payload):
    return status, {"api_version": "1", **payload}


def _error(status, code, message):
    return _api(status, {"error": {"code": code, "message": message}})


def list_domains(state_dir, now=None, limit=None, cursor=None):
    """Domains ordered by name, paged like the operator API's other lists
    (limit 1-500, default 100; next_cursor null on the last page)."""
    try:
        page_size = operator_view.page_limit(limit)
        after = operator_view.decode_cursor(cursor, [str])
    except operator_view.ViewError as failure:
        return _error(failure.status, failure.code, failure.message)
    args = ["list"] + (["--now", str(int(now))] if now is not None else [])
    code, result, _ = _read_backend(state_dir, *args)
    if code != 0 or result is None:
        return _error(503, "state_unavailable", "Domain state cannot be read.")
    page, next_cursor = operator_view.paginate(
        result["domains"], lambda row: (row["domain"],), page_size, after)
    return _api(200, {"domains": page, "next_cursor": next_cursor})


def get_domain(state_dir, domain, now=None):
    if not isinstance(domain, str) or not DOMAIN_RE.fullmatch(domain):
        return _error(400, "invalid_request", "Domain must be a lowercase .com name.")
    args = ["show", domain] + (["--now", str(int(now))] if now is not None else [])
    code, result, _ = _read_backend(state_dir, *args)
    if code == 3:
        return _error(404, "not_found", "Domain not found.")
    if code != 0 or result is None:
        return _error(503, "state_unavailable", "Domain state cannot be read.")
    return _api(200, {"domain": result})
