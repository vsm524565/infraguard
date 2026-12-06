"""Operator write actions on incidents (roadmap step 2): acknowledge and
close.

Contract: docs/architecture/operator-api.md ("Acknowledge an incident",
"Close an incident").

An action changes an incident record in alerts/incidents/open, which the
alert engine also rewrites. Every action therefore:

- takes the engine's own lock, alerts/run.lock, exclusively. The lock
  file is opened read-only and never created or replaced here: the
  installer provisions it. Waiting is bounded (LOCK_WAIT, monotonic);
  contention is 503 "busy". The engine skips a run while the lock is
  held, so it never rewrites an incident from a copy older than this
  action;
- re-reads the incident and compares its revision (the first 16 hex of
  the SHA-256 of the file bytes, as operator_view reports it) under that
  lock, and holds the lock through the write and the audit append;
- takes the actor only from the kernel (the socket peer UID), never from
  the request.

The incident record is the authority for its acknowledgement and closure.
The audit log (alerts/audit/operator-actions.jsonl) is a secondary,
append-only journal: a failure to append after the incident was
committed is reported (audit "incomplete") and logged, not undone.
"""

import fcntl
import hashlib
import json
import os
import pwd
import re
import stat
import sys
import tempfile
import time
from pathlib import Path

import operator_view

LOCK_WAIT = 5.0          # seconds, monotonic
LOCK_POLL = 0.05
# Declared request body limit per action: a close reason of 160 code
# points still fits when every one is an escaped astral character.
MAX_BODY_BYTES = {"acknowledge": 1024, "close": 2048, "silence": 2048}
MAX_ACTION_BYTES = MAX_BODY_BYTES["acknowledge"]
REASON_MAX = operator_view.REASON_MAX   # code points, after trimming
MEDIA_TYPE = "application/json"
REVISION_RE = re.compile(r"[0-9a-f]{16}")
AUDIT_FILE = "operator-actions.jsonl"
# Written by the alert engine while it saves a run (alert_engine.COMMIT_FILE;
# not imported, so this module needs nothing from the engine).
COMMIT_FILE = "commit.json"


def api(status, **fields):
    return status, {"api_version": operator_view.API_VERSION, **fields}


def failure(status, code, message, **fields):
    return api(status, error={"code": code, "message": message}, **fields)


def revision_of(data):
    return hashlib.sha256(data).hexdigest()[:16]


def username(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except (KeyError, OverflowError):
        return None


def log_error(message):
    sys.stderr.write(f"operator API: ERROR: {message}\n")
    sys.stderr.flush()


# ----------------------------------------------------------------- request

def _unique_members(pairs):
    """A JSON object, refusing a member name given twice (the decoder
    would otherwise keep the last one silently)."""
    names = [name for name, _ in pairs]
    if len(names) != len(set(names)):
        raise ValueError("duplicate member")
    return dict(pairs)


def _parse_body(content_type, body, members, shape):
    """The JSON object with exactly `members` and a valid revision, or a
    (status, body) refusal. Requires media type application/json
    (optionally with charset=utf-8); a member given twice is refused."""
    media, _, params = (content_type or "").partition(";")
    params = params.strip().lower()
    if media.strip().lower() != MEDIA_TYPE or params not in ("", "charset=utf-8"):
        return None, failure(415, "unsupported_media_type", "Send the body as application/json.")
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_members)
    except (UnicodeDecodeError, ValueError):
        return None, failure(400, "invalid_request", "The body is not valid JSON.")
    if not isinstance(data, dict) or set(data) != members:
        return None, failure(400, "invalid_request", f"The body must be exactly {shape}.")
    revision = data["revision"]
    if not isinstance(revision, str) or not REVISION_RE.fullmatch(revision):
        return None, failure(400, "invalid_request", "revision must be 16 lowercase hex digits.")
    return data, None


def parse_acknowledge(content_type, body):
    """The requested revision, or a (status, body) refusal: exactly
    {"revision": "<16 lowercase hex>"}."""
    data, refusal = _parse_body(content_type, body, {"revision"}, '{"revision": "..."}')
    return (None, refusal) if refusal else (data["revision"], None)


def normalize_reason(value):
    """The reason as stored, or None when it is not acceptable: a string
    of printable characters only (str.isprintable(): no control, format,
    separator other than the ordinary space, surrogate, private-use or
    unassigned code point), checked before trimming; trimmed at both
    ends only (case, internal spaces and Unicode form are kept); then 1
    to REASON_MAX code points."""
    if not isinstance(value, str) or not value.isprintable():
        return None
    value = value.strip(" ")
    return value if 1 <= len(value) <= REASON_MAX else None


def parse_close(content_type, body):
    """(revision, reason) or a (status, body) refusal: exactly
    {"revision": "<16 lowercase hex>", "reason": "<1-160 printable>"}."""
    data, refusal = _parse_body(content_type, body, {"revision", "reason"},
                                '{"revision": "...", "reason": "..."}')
    if refusal:
        return None, refusal
    reason = normalize_reason(data["reason"])
    if reason is None:
        return None, failure(400, "invalid_request",
                             f"reason must be 1 to {REASON_MAX} printable characters after trimming.")
    return (data["revision"], reason), None


def parse_silence(content_type, body):
    """(revision, reason, minutes) or a (status, body) refusal: exactly
    {"revision": "<16 lowercase hex>", "reason": "<1-160 printable>",
    "minutes": <JSON integer 5-1440>}."""
    data, refusal = _parse_body(content_type, body, {"revision", "reason", "minutes"},
                                '{"revision": "...", "reason": "...", "minutes": N}')
    if refusal:
        return None, refusal
    reason = normalize_reason(data["reason"])
    if reason is None:
        return None, failure(400, "invalid_request",
                             f"reason must be 1 to {REASON_MAX} printable characters after trimming.")
    minutes = data["minutes"]
    low, high = operator_view.MUTE_MINUTES
    if not isinstance(minutes, int) or isinstance(minutes, bool) or not low <= minutes <= high:
        return None, failure(400, "invalid_request", f"minutes must be a whole number from {low} to {high}.")
    return (data["revision"], reason, minutes), None


# -------------------------------------------------------------------- lock

def open_lock(alerts):
    """A read-only descriptor of the existing engine lock; never creates
    it. OSError when it is missing, a link, or not a regular file."""
    fd = os.open(alerts / "run.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("run.lock is not a regular file")
    return fd


def take_lock(fd, wait=None):
    """True once the exclusive lock is held; False after waiting `wait`
    seconds (default LOCK_WAIT) on the monotonic clock. Other errors
    raise OSError."""
    deadline = time.monotonic() + (LOCK_WAIT if wait is None else wait)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(LOCK_POLL)


# ------------------------------------------------------------ persistence

def read_record(path):
    """(bytes, record) of an incident file, None when absent. OSError or
    ValueError when it exists but cannot be read as an incident."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    return data, json.loads(data)


def fsync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def replace_record(path, data):
    """Atomically replace the incident file with `data`: a temporary file
    in the same directory (named like the engine's: .<name>.XXXX, never
    *.json), flushed, then os.replace. Returns "durable" when the
    directory was synced too, "uncertain" when the replace happened but
    the directory sync failed. OSError before the replace leaves the
    record unchanged (the temporary file is removed)."""
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    try:
        fsync_directory(path.parent)
        return "durable"
    except OSError as error:
        log_error(f"incident {path.stem} replaced but its directory could not be synced: {error}")
        return "uncertain"


def _write_all(fd, data):
    """Write every byte of `data` (os.write may write fewer)."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("audit write made no progress")
        view = view[written:]


def _end_of_last_line(fd):
    """The audit log's length without a trailing partial line, truncating
    such a fragment (left by an append that failed and could not undo
    itself). Every append happens under the engine lock, so nothing else
    is writing meanwhile."""
    size = os.fstat(fd).st_size
    if size == 0 or os.pread(fd, 1, size - 1) == b"\n":
        return size
    keep, position = 0, size
    while position > 0:
        step = min(65536, position)
        position -= step
        newline = os.pread(fd, step, position).rfind(b"\n")
        if newline != -1:
            keep = position + newline + 1
            break
    os.ftruncate(fd, keep)
    log_error(f"audit log ended in a partial line ({size - keep} bytes); removed it")
    return keep


def append_audit(alerts, event):
    """Append one complete event line to the audit log and sync it:
    "recorded", or "incomplete" (logged) when any step fails. A failed
    append is truncated back to where it started, so it never leaves a
    fragment that would corrupt the next event; if even that fails, the
    next append removes the fragment first."""
    directory = alerts / "audit"
    path = directory / AUDIT_FILE
    line = (json.dumps(event, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
    try:
        created = not os.path.lexists(path)
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o640)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("the audit log is not a regular file")
            start = _end_of_last_line(fd)
            try:
                _write_all(fd, line)
                os.fsync(fd)
            except OSError:
                try:
                    os.ftruncate(fd, start)
                    os.fsync(fd)
                except OSError as undo:
                    log_error(f"could not remove a partial audit line: {undo}")
                raise
        finally:
            os.close(fd)
        if created:
            fsync_directory(directory)
        return "recorded"
    except OSError as error:
        log_error(f"audit record for {event['action']} of incident {event['incident_id']} "
                  f"not written: {error}")
        return "incomplete"


def iso_of(value):
    return operator_view.iso(value) if isinstance(value, (int, float)) else None


# ----------------------------------------------------------------- action

def _run(state_dir, uid, locked, *args, now=None):
    """Run `locked(alerts, *args, uid, now)` holding the engine lock: 403
    without a verified UID, 503 when the lock cannot be opened, is busy
    past LOCK_WAIT, or state cannot be read or written."""
    if uid is None:
        return failure(403, "forbidden", "The caller's user ID could not be verified.")
    alerts = Path(state_dir) / "alerts"
    try:
        lock = open_lock(alerts)
    except OSError:
        return failure(503, "state_unavailable", "The alert engine lock cannot be opened.")
    try:
        if not take_lock(lock):
            return failure(503, "busy", "The alert engine is running; try again shortly.")
        return locked(alerts, *args, uid, time.time() if now is None else now)
    except OSError:
        return failure(503, "state_unavailable", "Incident state cannot be read or written.")
    finally:
        os.close(lock)  # releases the lock


def _current(alerts, incident_id):
    """(path, bytes, record, None) for an incident in open storage, or
    (None, None, None, refusal): 503 first while the engine's last save is
    not complete (a commit record waits: the files may not show it yet,
    and the engine would overwrite a change made now) or its removal
    cannot be made durable, 404 when absent
    (including archived-only), 503 when it cannot be read as this incident
    or its state is neither "open" nor "resolved"."""
    try:
        os.lstat(alerts / COMMIT_FILE)
        return None, None, None, failure(503, "state_unavailable",
                                         "The alert engine is completing a save; try again shortly.")
    except FileNotFoundError:
        pass
    # The record may be gone from view but its removal not yet durable: it
    # could come back after a power loss and overwrite this change. Syncing
    # alerts/ makes the removal durable first; a failure is 503 (_run).
    fsync_directory(alerts)
    path = alerts / "incidents" / "open" / f"{incident_id}.json"
    try:
        found = read_record(path)
    except (OSError, ValueError):
        return None, None, None, failure(503, "state_unavailable", "The incident record cannot be read.")
    if found is None:
        return None, None, None, failure(404, "not_found", "Incident not found among open incidents.")
    data, record = found
    if (not isinstance(record, dict) or record.get("id") != incident_id
            or record.get("state") not in ("open", "resolved")):
        # Only the engine's two states are eligible: a record with another
        # or no state is unreadable state, never treated as recovered.
        return None, None, None, failure(503, "state_unavailable", "The incident record cannot be read.")
    return path, data, record, None


def _closed_conflict(record, current):
    return failure(409, "incident_closed", "The incident is closed; read it again.", revision=current)


def acknowledge(state_dir, incident_id, revision, uid, now=None):
    """(status, body) for acknowledging one incident. `incident_id` and
    `revision` are already validated; `uid` is the kernel peer UID."""
    return _run(state_dir, uid, _acknowledge_locked, incident_id, revision, now=now)


def _acknowledge_locked(alerts, incident_id, revision, uid, now):
    path, data, record, refusal = _current(alerts, incident_id)
    if refusal:
        return refusal

    current = revision_of(data)
    if operator_view.is_closed(record):
        return _closed_conflict(record, current)
    if record.get("state") != "open":
        return failure(409, "incident_recovered",
                       "The incident has recovered; there is nothing to acknowledge.",
                       revision=current)
    if record.get("acknowledged") is True:
        return api(200, changed=False, incident_id=incident_id, revision=current,
                   acknowledged_at=iso_of(record.get("acknowledged_at")),
                   acknowledged_by=operator_view.acknowledged_by(record), audit="not_written")
    if revision != current:
        return failure(409, "stale_revision",
                       "The incident changed since it was read; read it again.",
                       revision=current)

    actor = {"uid": uid, "user": username(uid)}
    record["acknowledged"] = True
    record["acknowledged_at"] = now
    record["acknowledged_by"] = actor
    new_data = json.dumps(record, separators=(",", ":")).encode("utf-8")
    commit = replace_record(path, new_data)     # OSError before the replace: 503, unchanged
    new_revision = revision_of(new_data)

    audit = append_audit(alerts, {
        "action": "acknowledge", "incident_id": incident_id,
        "uid": uid, "user": actor["user"], "at": operator_view.iso(now),
        "revision_before": current, "revision_after": new_revision,
    })
    return api(200, changed=True, incident_id=incident_id, revision=new_revision,
               acknowledged_at=operator_view.iso(now), acknowledged_by=actor,
               audit=audit, commit=commit)


def close(state_dir, incident_id, revision, reason, uid, now=None):
    """(status, body) for closing one incident with a normalized reason
    (parse_close). Active and recovered records still in open storage are
    eligible, acknowledged or not."""
    return _run(state_dir, uid, _close_locked, incident_id, revision, reason, now=now)


def _closure(record):
    return {"closed_at": iso_of(record.get("closed_at")),
            "closed_by": operator_view.closed_by(record),
            "close_reason": operator_view.close_reason(record)}


def _close_locked(alerts, incident_id, revision, reason, uid, now):
    path, data, record, refusal = _current(alerts, incident_id)
    if refusal:
        return refusal

    current = revision_of(data)
    condition = operator_view.condition_of(record)
    if operator_view.is_closed(record):
        if operator_view.close_reason(record) == reason:
            return api(200, changed=False, incident_id=incident_id, revision=current,
                       condition=condition, lifecycle="closed", audit="not_written",
                       **_closure(record))
        return _closed_conflict(record, current)
    if revision != current:
        return failure(409, "stale_revision",
                       "The incident changed since it was read; read it again.",
                       revision=current)

    prior = operator_view.lifecycle_of(record)
    actor = {"uid": uid, "user": username(uid)}
    record["closed_at"] = now
    record["closed_by"] = actor
    record["close_reason"] = reason
    new_data = json.dumps(record, separators=(",", ":")).encode("utf-8")
    commit = replace_record(path, new_data)     # OSError before the replace: 503, unchanged
    new_revision = revision_of(new_data)

    audit = append_audit(alerts, {
        "action": "close", "incident_id": incident_id,
        "uid": uid, "user": actor["user"], "at": operator_view.iso(now),
        "revision_before": current, "revision_after": new_revision,
        "reason": reason, "prior_lifecycle": prior, "condition": condition,
    })
    return api(200, changed=True, incident_id=incident_id, revision=new_revision,
               condition=condition, lifecycle="closed", audit=audit, commit=commit,
               **_closure(record))


def silence(state_dir, incident_id, revision, reason, minutes, uid, now=None):
    """(status, body) for silencing one active occurrence's notifications
    for `minutes` (parse_silence), from now (server time, under the
    lock). Closed or acknowledged active incidents are eligible; a
    recovered one is not."""
    return _run(state_dir, uid, _silence_locked, incident_id, revision, reason, minutes, now=now)


def _silence_locked(alerts, incident_id, revision, reason, minutes, uid, now):
    path, data, record, refusal = _current(alerts, incident_id)
    if refusal:
        return refusal

    current = revision_of(data)
    if record.get("state") != "open":
        return failure(409, "incident_recovered",
                       "The incident has recovered; there is nothing to silence.",
                       revision=current)
    mute = operator_view.mute_of(record, now)
    if mute is not None and mute["reason"] == reason and mute["minutes"] == minutes:
        return api(200, changed=False, incident_id=incident_id, revision=current,
                   incident_silence=operator_view.incident_silence(record, now), audit="not_written")
    if revision != current:
        return failure(409, "stale_revision",
                       "The incident changed since it was read; read it again.",
                       revision=current)

    previous = operator_view.iso(mute["until"]) if mute is not None else None
    actor = {"uid": uid, "user": username(uid)}
    record["mute_until"] = now + minutes * 60
    record["muted_at"] = now
    record["muted_by"] = actor
    record["mute_reason"] = reason
    record["mute_minutes"] = minutes
    new_data = json.dumps(record, separators=(",", ":")).encode("utf-8")
    commit = replace_record(path, new_data)     # OSError before the replace: 503, unchanged
    new_revision = revision_of(new_data)
    view = operator_view.incident_silence(record, now)

    audit = append_audit(alerts, {
        "action": "silence", "incident_id": incident_id,
        "uid": uid, "user": actor["user"], "at": operator_view.iso(now),
        "revision_before": current, "revision_after": new_revision,
        "reason": reason, "minutes": minutes,
        "previous_until": previous, "until": view["until"],
    })
    return api(200, changed=True, incident_id=incident_id, revision=new_revision,
               incident_silence=view, audit=audit, commit=commit)
