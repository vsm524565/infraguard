"""Save a new domain (create only). Design: docs/architecture/domain-setup-save.md.
Editing a saved domain (domain_setup_update.py) shares _transaction and
_commit, so both serialize on the same lock and journal.

    save(draft, *, config_path, state_dir, actor, request_id,
         expected_revision, now=None) -> result

The draft is the raw wizard draft. It is checked again with
domain_setup.preview(), merged into the existing infraguard.domain-config
v1 file, and the exact bytes to be written are checked by the fixed
dispatcher command `domain-dispatch.sh validate --config FILE` before they
replace the file. Paths are supplied by the trusted caller; nothing is
derived from the draft. No crontab, Telegram, route or UI here.

Under state_dir/domain-setup.lock (flock, bounded wait), every save:

1. completes any save a crash left open (see Audit);
2. answers a repeated request_id from the journal instead of saving twice;
3. refuses a stale expected_revision, an existing domain, and a timezone
   other than the saved one (one zone per file: changing it would
   reschedule every domain);
4. writes intent -> replaces domains.json atomically and durably ->
   writes committed.

Audit: state_dir/domain-setup-audit.jsonl, one JSON line per event,
each synced. An intent names the actor, request and the SHA-256 of the
new file. Completion ("saved") is reported only after the committed line
is durable. An intent left last in the journal is resolved at the next
save by comparing the file on disk with the intent's hash: committed if
it matches and its directory syncs, aborted if not. If that sync fails
the intent stays open and every save answers pending until it succeeds.
Only this transaction's temporary file is removed; orphans left by a
crash are an administrator's to delete (see the design note).

Result keys: status, saved, code, message, errors (per wizard step),
domain, revision, current_revision, audit. status is one of saved,
duplicate, invalid, conflict, busy, unavailable, pending.
"""

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

import domain_setup
from operator_actions import _write_all, fsync_directory, take_lock

LOCK_FILE = "domain-setup.lock"
JOURNAL_FILE = "domain-setup-audit.jsonl"
TEMP_PREFIX = ".domains.json.save-"
LOCK_WAIT = 5.0                  # seconds, monotonic
JOURNAL_TAIL = 1 << 20           # bytes read for recovery and duplicates
MAX_CONFIG_BYTES = 262144        # domain-dispatch.sh MAX_CONFIG_BYTES
MAX_REVISION = 999999999         # domain-dispatch.sh revision rule
NEW_FILE_MODE = 0o644            # the configuration holds no secrets

REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")
USER_RE = re.compile(r"[a-z_][a-z0-9_.-]{0,31}")   # panel/auth.py USERNAME_RE
ACTOR_VIA = ("operator-api", "panel")


def log_error(message):
    sys.stderr.write(f"domain setup save: ERROR: {message}\n")
    sys.stderr.flush()


def _errors():
    return domain_setup._Errors()


def _result(status, errors=None, code=None, message=None, domain=None, revision=None,
            current_revision=None, audit=None):
    return {"status": status, "saved": status in ("saved", "duplicate"), "code": code,
            "message": message, "errors": (errors or _errors()).by_step, "domain": domain,
            "revision": revision, "current_revision": current_revision, "audit": audit}


def _refuse(status, code, message, **fields):
    return _result(status, code=code, message=message, **fields)


def check_actor(actor):
    """The actor dict as stored, or ValueError. The caller has
    authenticated it (socket peer UID or panel session); a request body
    never supplies it."""
    if not isinstance(actor, dict) or set(actor) - {"user", "uid", "via"}:
        raise ValueError("actor: expected user, uid and via")
    user, uid, via = actor.get("user"), actor.get("uid"), actor.get("via")
    if not isinstance(user, str) or not USER_RE.fullmatch(user):
        raise ValueError("actor.user: not a valid user name")
    if uid is not None and (type(uid) is not int or uid < 0):
        raise ValueError("actor.uid: must be a non-negative integer or None")
    if via not in ACTOR_VIA:
        raise ValueError(f"actor.via: must be one of {', '.join(ACTOR_VIA)}")
    return {"user": user, "uid": uid, "via": via}


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _iso(now):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))


# ------------------------------------------------------------------ journal

def _open_journal(state_dir, name=JOURNAL_FILE):
    """A descriptor of the journal (state_dir/name), opened for append
    (created when missing). A trailing fragment left by a failed append is
    removed first. domain_notifications.py passes its own name."""
    path = state_dir / name
    created = not os.path.lexists(path)
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o640)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("the audit journal is not a regular file")
        if created:
            fsync_directory(state_dir)
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            start = max(0, size - JOURNAL_TAIL)
            tail = os.pread(fd, size - start, start)
            cut = tail.rfind(b"\n")
            if cut == -1 and start > 0:
                raise OSError("the audit journal ends in an over-long partial line")
            os.ftruncate(fd, start + cut + 1)
            os.fsync(fd)
            log_error(f"audit journal ended in a partial line ({size - start - cut - 1} bytes); removed it")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_tail(fd):
    """Records from the last JOURNAL_TAIL bytes, oldest first. A line that
    is not a JSON object is None."""
    size = os.fstat(fd).st_size
    start = max(0, size - JOURNAL_TAIL)
    lines = os.pread(fd, size - start, start).split(b"\n")[:-1]
    if start > 0:
        lines = lines[1:]   # may begin mid-line
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            record = None
        records.append(record if isinstance(record, dict) else None)
    return records


def _append(fd, record):
    """Append one line and sync it; on failure truncate back to where it
    started and raise OSError."""
    line = (json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
    start = os.fstat(fd).st_size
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


# ------------------------------------------------------------ configuration

def _read_config(path):
    """bytes of the configuration, None when absent. OSError when it is not
    a regular file or too large. At most MAX_CONFIG_BYTES + 1 bytes are
    read, even if the file grows after the size check."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("the configuration is not a regular file")
        if info.st_size > MAX_CONFIG_BYTES:
            raise OSError("the configuration is larger than the dispatcher accepts")
        chunks, total = [], 0
        while total <= MAX_CONFIG_BYTES:
            chunk = os.read(fd, min(65536, MAX_CONFIG_BYTES + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > MAX_CONFIG_BYTES:
            raise OSError("the configuration is larger than the dispatcher accepts")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _write_temp(path, data):
    """A synced temporary file beside the configuration (same filesystem,
    so the rename is atomic). Keeps the existing file's mode (and owner
    when running as root)."""
    fd, temp = tempfile.mkstemp(prefix=TEMP_PREFIX, dir=path.parent)
    try:
        try:
            old = os.lstat(path)
            mode = stat.S_IMODE(old.st_mode)
            if os.geteuid() == 0:
                os.fchown(fd, old.st_uid, old.st_gid)
        except FileNotFoundError:
            mode = NEW_FILE_MODE
        os.fchmod(fd, mode)
        _write_all(fd, data)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        _unlink(temp)
        raise
    os.close(fd)
    return Path(temp)


def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _replace_config(temp, path):
    """os.replace then sync the directory. OSError from the replace leaves
    the old file; from the sync, the new file is visible but not durable."""
    os.replace(temp, path)
    fsync_directory(path.parent)


def _validate(temp, errors):
    """Fixed, bounded dispatcher check of the exact bytes to be saved."""
    try:
        scratch = tempfile.mkdtemp(prefix="infraguard-save-")
    except OSError as error:
        log_error(f"no scratch directory for the configuration check: {error}")
        errors.add("review", "The configuration check is unavailable.")
        return
    try:
        deadline = time.monotonic() + domain_setup.CALL_TIMEOUT
        status, stdout, stderr = domain_setup._run(scratch, deadline, "validate",
                                                   "--config", str(temp))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if status == 0 and stdout.startswith("Configuration is valid:"):
        return
    if status == 2:
        for line in stderr.strip().splitlines()[:20]:
            errors.add("review", line[:200])
        if not errors.any("review"):
            errors.add("review", "The configuration check refused the setup.")
    elif status == "timeout":
        errors.add("review", "The configuration check timed out. Try again.")
    elif status in (0, "malformed"):
        errors.add("review", "The configuration check returned unexpected output.")
    else:
        errors.add("review", "The configuration check is unavailable.")


# ----------------------------------------------------------------- recovery

class Unconfirmed(Exception):
    """An open intent whose file is visible but cannot be made durable yet.
    The intent stays last, so every later save stops here until it can."""


def _recover(fd, config_path, now):
    """Resolve an intent left last in the journal. Returns the records.
    OSError when the journal or the configuration cannot be read; ValueError
    when the last line is not a record; Unconfirmed when the matching file
    cannot be synced (nothing is appended)."""
    records = _read_tail(fd)
    if not records:
        return records
    last = records[-1]
    if last is None:
        raise ValueError("the last audit line is not a record")
    if last.get("event") != "intent":
        return records
    data = _read_config(config_path)
    landed = data is not None and _sha256(data) == last.get("config_sha256")
    if landed:
        # The rename may be visible but not durable (its directory sync
        # failed). Never record committed for a file a crash could undo.
        try:
            fsync_directory(config_path.parent)
        except OSError as error:
            raise Unconfirmed(str(error)) from error
    event = dict(last, event="committed" if landed else "aborted", at=_iso(now), recovered=True)
    _append(fd, event)
    records.append(event)
    return records


def _previous(records, request_id):
    """The last terminal record for request_id, or None."""
    for record in reversed(records):
        if record and record.get("request_id") == request_id \
                and record.get("event") in ("committed", "aborted"):
            return record
    return None


# --------------------------------------------------------------------- save

def _draft_digest(preview):
    canonical = json.dumps({"config": preview["config"], "notifications": preview["notifications"]},
                           separators=(",", ":"), sort_keys=True)
    return _sha256(canonical.encode("utf-8"))


def _check_request(request_id, expected_revision, errors):
    if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
        errors.add("review", "request_id: 16-64 letters, digits, - or _")
    if type(expected_revision) is not int or not 0 <= expected_revision <= MAX_REVISION:
        errors.add("review", f"expected_revision: a whole number from 0 to {MAX_REVISION}")


def _merge(data, entry, zone, expected_revision, errors):
    """(config, revision) with the new domain appended, or a refusal result."""
    name = entry["domain"]
    if data is None:
        current, config = 0, {"schema": domain_setup.SCHEMA,
                              "schema_version": domain_setup.SCHEMA_VERSION,
                              "timezone": zone, "domains": []}
    else:
        try:
            config = json.loads(data)
        except (UnicodeDecodeError, ValueError, RecursionError):
            config = None
        if not isinstance(config, dict) or not isinstance(config.get("domains"), list):
            return None, _refuse("unavailable", "config_unreadable",
                                 "The saved domain configuration cannot be read.")
        current = config.get("revision", 0)
        if type(current) is not int:
            return None, _refuse("unavailable", "config_unreadable",
                                 "The saved configuration has an invalid revision.")
    if current != expected_revision:
        return None, _refuse("conflict", "stale_revision",
                             "The domain configuration changed since this setup was opened. "
                             "Review it again.", domain=name, current_revision=current)
    if any(isinstance(d, dict) and d.get("domain") == name for d in config["domains"]):
        return None, _refuse("conflict", "domain_exists", f"{name} is already monitored.",
                             domain=name, current_revision=current)
    saved_zone = config.get("timezone", "UTC")
    if config["domains"] and saved_zone != zone:
        errors.add("schedules", f"timezone: saved domains use {saved_zone}; use {saved_zone} "
                   "(one zone applies to every domain, and changing it would reschedule them)")
        return None, _result("invalid", errors, domain=name, current_revision=current)
    if current >= MAX_REVISION:
        return None, _refuse("unavailable", "revision_exhausted",
                             "The configuration revision cannot be increased.")
    config["revision"] = current + 1
    config["domains"].append(entry)
    return config, None


def save(draft, *, config_path, state_dir, actor, request_id, expected_revision, now=None):
    """Add one domain to config_path. See the module docstring."""
    actor = check_actor(actor)
    config_path, state_dir = Path(config_path), Path(state_dir)
    errors = _errors()
    _check_request(request_id, expected_revision, errors)
    preview = domain_setup.preview(draft, now)
    for step, messages in preview["errors"].items():
        for message in messages:
            errors.add(step, message)
    notifications = preview["notifications"]
    if notifications and notifications["channel"] != "none":
        errors.add("notifications", "notifications.channel: Telegram cannot be saved yet; "
                   "choose none (the domain configuration has no notification settings)")
    domain = preview["config"]["domains"][0]["domain"] if preview["config"] else None
    if errors.any():
        return _result("invalid", errors, domain=domain)

    now = time.time() if now is None else now
    return _transaction(state_dir, config_path, now, domain, lambda journal, records: _locked(
        journal, records, preview, config_path, actor, request_id, expected_revision, now, errors))


def _transaction(state_dir, config_path, now, name, body):
    """body(journal, records) with the shared save lock held and any open
    intent resolved first. Create and update both run here, so they
    serialize on one lock and one journal."""
    try:
        lock = os.open(state_dir / LOCK_FILE,
                       os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        return _refuse("unavailable", "state_unavailable", "The save lock cannot be opened.")
    try:
        try:
            locked = take_lock(lock, LOCK_WAIT)
        except OSError as error:
            log_error(f"save lock cannot be taken: {error}")
            return _refuse("unavailable", "state_unavailable", "The save lock cannot be taken.")
        if not locked:
            return _refuse("busy", "busy", "Another save is in progress; try again shortly.")
        try:
            journal = _open_journal(state_dir)
        except OSError as error:
            log_error(f"audit journal cannot be opened: {error}")
            return _refuse("unavailable", "audit_unavailable",
                           "The audit journal cannot be opened.")
        try:
            try:
                records = _recover(journal, config_path, now)
            except Unconfirmed as error:
                log_error(f"an earlier save is visible but not yet durable: {error}")
                return _refuse("pending", "commit_unconfirmed",
                               "An earlier save could not be confirmed yet. "
                               "Retry with the same request ID.", domain=name, audit="pending")
            except (OSError, ValueError) as error:
                log_error(f"an earlier save cannot be resolved: {error}")
                return _refuse("unavailable", "audit_unavailable",
                               "An earlier save cannot be resolved; "
                               "the audit journal needs attention.")
            return body(journal, records)
        finally:
            os.close(journal)
    finally:
        os.close(lock)   # releases the lock


def _locked(journal, records, preview, config_path, actor, request_id, expected_revision,
            now, errors):
    entry = preview["config"]["domains"][0]
    name = entry["domain"]
    digest = _draft_digest(preview)
    earlier = _previous(records, request_id)
    if earlier and "op" in earlier:
        # Used by another operation (an update): never a create's retry.
        return _refuse("conflict", "request_reused",
                       "This request ID was already used for a different save.", domain=name)
    if earlier and earlier["event"] == "committed":
        if earlier.get("digest") == digest and earlier.get("actor") == actor:
            return _result("duplicate", domain=name, revision=earlier.get("to_revision"),
                           audit="recorded")
        return _refuse("conflict", "request_reused",
                       "This request ID was already used for a different save.", domain=name)

    try:
        data = _read_config(config_path)
    except OSError as error:
        log_error(f"configuration cannot be read: {error}")
        return _refuse("unavailable", "config_unreadable",
                       "The saved domain configuration cannot be read.")
    config, refusal = _merge(data, entry, preview["config"]["timezone"],
                             expected_revision, errors)
    if refusal:
        return refusal
    body = (json.dumps(config, indent=2, ensure_ascii=True) + "\n").encode("utf-8")
    if len(body) > MAX_CONFIG_BYTES:
        errors.add("review", f"The configuration would exceed {MAX_CONFIG_BYTES} bytes.")
        return _result("invalid", errors, domain=name, current_revision=expected_revision)
    return _commit(journal, config_path, body, config["revision"], actor, request_id,
                   digest, name, expected_revision, now, errors)


def _commit(journal, config_path, body, revision, actor, request_id, digest, name,
            from_revision, now, errors, op=None, extra=None):
    """Write, check, record intent, replace, record committed. op names a
    non-create operation in both records; a create's records have none.
    extra: more fields for both records (domain_import lists its domains)."""
    try:
        temp = _write_temp(config_path, body)
    except OSError as error:
        log_error(f"configuration cannot be written: {error}")
        return _refuse("unavailable", "config_unwritable", "The configuration cannot be written.",
                       domain=name)
    try:
        _validate(temp, errors)
        if errors.any():
            return _result("invalid", errors, domain=name, current_revision=from_revision)
        intent = {"v": 1, "event": "intent", "at": _iso(now), "request_id": request_id,
                  "actor": actor, "domain": name, "digest": digest,
                  "from_revision": from_revision, "to_revision": revision,
                  "config_sha256": _sha256(body)}
        if op is not None:
            intent["op"] = op
        if extra:
            intent.update(extra)
        try:
            _append(journal, intent)
        except OSError as error:
            log_error(f"audit intent not written; nothing saved: {error}")
            return _refuse("unavailable", "audit_unavailable",
                           "The save could not be recorded; nothing was changed.", domain=name)
        try:
            _replace_config(temp, config_path)
        except OSError as error:
            # Replaced or not, the next save resolves the intent from the file itself.
            log_error(f"configuration replace not confirmed: {error}")
            return _refuse("pending", "commit_unconfirmed",
                           "The save could not be confirmed. Retry with the same request ID.",
                           domain=name, audit="pending")
        try:
            _append(journal, dict(intent, event="committed", at=_iso(now), recovered=False))
        except OSError as error:
            log_error(f"configuration saved (revision {revision}) but not yet recorded: {error}")
            return _refuse("pending", "audit_pending",
                           "Saved, but the audit record is not complete. "
                           "Retry with the same request ID.", domain=name,
                           revision=revision, audit="pending")
        return _result("saved", domain=name, revision=revision, audit="recorded")
    finally:
        _unlink(temp)   # gone after a replace; removed otherwise
