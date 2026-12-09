"""Explicit Telegram test messages for the panel (alerts/tests/).

An operator request (operator_alerting.py) queues one record here; the
alert engine sends it on its next run, with the credentials it loaded, so
the operator API service (no network, no token) never sends anything.
A test works while the channel is still disabled, so the order can be:
save credentials, test, then enable.

A record is bound to the credential revision it was requested for
(ALERT_CREDENTIAL_REVISION). At send time:

    record < current   the credentials changed since: "superseded", never sent
    record > current   this run loaded older settings: kept for the next run
    equal              sent

so a queued test can never reach a chat or bot it was not requested for.

Bounds: one live test; 60 s between requests; a test older than 10 min
expires unsent; at most 3 attempts (credential errors fail at once, no
hourly retry); the newest 20 finished records or 7 days are kept. The
message text is fixed (no user text). Results are redacted codes from
alert_engine.FAILURE_TEXT. Never a token or Telegram's own text.
"""

import fcntl
import json
import os
import re
import time
import uuid
from pathlib import Path

import alert_telegram

DIRECTORY = "tests"
NAME = re.compile(r"[0-9]{15}-[0-9a-f]{32}\.json")
SCHEMA = 1
COOLDOWN = 60            # seconds between requests
EXPIRY = 600             # a queued test older than this is not sent
MAX_ATTEMPTS = 3
RETRY_DELAYS = (30, 60)  # after attempt 1 and 2
KEEP_RECORDS = 20
KEEP_SECONDS = 7 * 86400
SEND_TIMEOUT = 10
SEND_BUDGET = 20         # alert_engine.SEND_BUDGET (a test keeps them equal)

LIVE = "queued"
TERMINAL = ("sent", "failed", "expired", "superseded")
STATES = (LIVE, *TERMINAL)


def _read(path):
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(record, dict) or record.get("schema") != SCHEMA
            or record.get("state") not in STATES
            or not isinstance(record.get("id"), str) or not re.fullmatch(r"[0-9a-f]{32}", record["id"])
            or type(record.get("revision")) is not int
            or not isinstance(record.get("created"), (int, float))
            or type(record.get("attempts")) is not int):
        return None
    return record


def _write(path, record):
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(json.dumps(record, sort_keys=True) + "\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def records(directory):
    """[(path, record)] oldest first; unreadable files are skipped."""
    found = []
    for path in sorted(Path(directory).glob("*.json")):
        if NAME.fullmatch(path.name):
            record = _read(path)
            if record is not None:
                found.append((path, record))
    return found


def enqueue(state_dir, revision, uid, now=None):
    """Queue one test for credential `revision`. Returns (status, fields):
    ("queued", {"id", "created"}), ("busy", {}) when a test is waiting,
    ("too_soon", {"retry_after"}) inside the cooldown, or
    ("unavailable", {}) when the directory cannot be used."""
    now = time.time() if now is None else now
    directory = Path(state_dir) / "alerts" / DIRECTORY
    try:
        lock = os.open(directory / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        return "unavailable", {}
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = records(directory)
        if any(record["state"] == LIVE for _, record in existing):
            return "busy", {}
        if existing:
            wait = existing[-1][1]["created"] + COOLDOWN - now
            if wait > 0:
                return "too_soon", {"retry_after": int(wait) + 1}
        identifier = uuid.uuid4().hex
        record = {"schema": SCHEMA, "id": identifier, "state": LIVE, "created": now,
                  "revision": revision, "requested_by_uid": uid, "attempts": 0,
                  "next_attempt": now, "code": None, "finished": None}
        try:
            _write(directory / f"{int(now * 1000):015d}-{identifier}.json", record)
        except OSError:
            return "unavailable", {}
        return "queued", {"id": identifier, "created": now}
    finally:
        os.close(lock)


def summary(state_dir):
    """The newest record as redacted fields, or None."""
    directory = Path(state_dir) / "alerts" / DIRECTORY
    found = records(directory) if directory.is_dir() else []
    if not found:
        return None
    record = found[-1][1]
    return {"id": record["id"], "state": record["state"], "code": record.get("code"),
            "revision": record["revision"], "requested_at": record["created"],
            "finished_at": record.get("finished")}


def _finish(path, record, state, now, code=None):
    record.update(state=state, finished=now, code=code)
    _write(path, record)


def deliver(delivery):
    """Send due tests, expire or supersede the rest, prune old records.
    `delivery` is alert_engine.AlertDelivery. Runs whether or not the
    channel is enabled."""
    import alert_engine  # noqa: E402  (the engine imports this module)

    directory = delivery.root / DIRECTORY
    if not directory.is_dir():
        return
    settings, now = delivery.settings, delivery.now
    revision = getattr(settings, "credential_revision", 0)
    configured = bool(settings.telegram_token and settings.telegram_chat_id)

    for path, record in records(directory):
        if record["state"] != LIVE:
            continue
        try:
            if now - record["created"] > EXPIRY:
                _finish(path, record, "expired", now)
            elif record["revision"] < revision:
                _finish(path, record, "superseded", now)
            elif record["revision"] > revision:
                continue                      # this run loaded older settings
            elif not configured:
                _finish(path, record, "failed", now, "not_configured")
            elif record.get("next_attempt", 0) > now:
                continue
            elif time.monotonic() - delivery.started > SEND_BUDGET:
                break
            else:
                text = f"{settings.master_name} InfraGuard test message ({record['id'][:8]})."
                try:
                    alert_telegram.send_message(settings.telegram_token, settings.telegram_chat_id,
                                                text, timeout=SEND_TIMEOUT)
                except alert_telegram.TelegramError as error:
                    code, _ = alert_engine.failure(error)
                    record["attempts"] += 1
                    if error.retryable and record["attempts"] < MAX_ATTEMPTS:
                        record["next_attempt"] = now + (error.retry_after
                                                        or RETRY_DELAYS[record["attempts"] - 1])
                        record["code"] = code
                        _write(path, record)
                    else:
                        _finish(path, record, "failed", now, code)
                else:
                    _finish(path, record, "sent", now)
                    alert_engine.log("INFO", f"test message {record['id'][:8]} sent")
        except OSError as error:
            alert_engine.log("ERROR", f"test queue: cannot update a record: {error.strerror}")

    _prune(directory, now)


def supersede_live(root, now):
    """End every waiting test as superseded (credentials changed without a
    new revision, for example a hand edit). Returns how many."""
    count = 0
    directory = Path(root) / DIRECTORY
    for path, record in records(directory) if directory.is_dir() else []:
        if record["state"] == LIVE:
            try:
                _finish(path, record, "superseded", now)
                count += 1
            except OSError:
                pass
    return count


def _prune(directory, now):
    finished = [(path, record) for path, record in records(directory) if record["state"] in TERMINAL]
    for position, (path, record) in enumerate(reversed(finished)):
        stamp = record.get("finished") or record["created"]
        if position >= KEEP_RECORDS or now - stamp > KEEP_SECONDS:
            path.unlink(missing_ok=True)
