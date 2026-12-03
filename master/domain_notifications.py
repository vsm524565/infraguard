"""Per-domain notification preferences, Phase A: saved and read only.
Design and order of checks: docs/architecture/domain-notifications-backend-plan.md.

    view(domain, *, config_path, state_dir) -> (code, body)
    set_preferences(settings, *, domain, config_path, state_dir, actor, request_id,
                    expected_revision, now=None) -> result (as domain_setup_save.save)

The store (state_dir/notifications/) is separate from domains.json, which
is never written here. Nothing sends, reads alerting.conf or touches the
network. A custom chat ID is kept only in the store file: responses, audit
records and log lines carry a masked form, and no message echoes a value.
Lock order: domain setup lock, then the notifications lock.
"""

import json
import os
import re
import stat
import tempfile
import time
from pathlib import Path

import domain_setup
import domain_setup_save as save_mod
import domain_setup_update as update_mod
from operator_actions import _write_all, fsync_directory, take_lock

SCHEMA = "infraguard.domain-notifications"
SCHEMA_VERSION = 1
STORE_DIR = "notifications"
STORE_FILE = "domain-notifications.json"
LOCK_FILE = "notifications.lock"
JOURNAL_FILE = "notifications-audit.jsonl"
TEMP_PREFIX = ".domain-notifications.json.save-"
DIR_MODE = 0o750
FILE_MODE = 0o640
OP = "notifications.set"
MAX_DOMAINS = 500
MODES = ("none", "telegram")
CONNECTIONS = ("default",)
ACTIONS = ("keep", "global", "replace")
CHAT_ID_RE = re.compile(r"-?[1-9][0-9]{0,19}")
STORE_KEYS = {"schema", "schema_version", "domains"}
ENTRY_KEYS = {"revision", "mode", "connection", "destination"}
SETTINGS_KEYS = {"mode", "connection", "destination"}
STEP = "notifications"
REUSED = "This request ID was already used for a different save."


class Unreadable(ValueError):
    """The store exists but cannot be used. Messages never hold a value."""


def load(data):
    """The store (empty when data is None); Unreadable on anything outside
    the schema. A present file never falls back to defaults."""
    if data is None:
        return {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "domains": {}}
    try:
        # Duplicate keys and NaN/Infinity are refused (update_mod's hooks).
        store = json.loads(data.decode("utf-8"), object_pairs_hook=update_mod._no_duplicates,
                           parse_constant=update_mod._no_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Unreadable("not a readable JSON object") from None
    if not isinstance(store, dict) or set(store) != STORE_KEYS or store["schema"] != SCHEMA \
            or type(store["schema_version"]) is not int or store["schema_version"] != SCHEMA_VERSION \
            or not isinstance(store["domains"], dict) or len(store["domains"]) > MAX_DOMAINS:
        raise Unreadable("not a notifications store")
    for name, entry in store["domains"].items():
        if not domain_setup.DOMAIN_RE.fullmatch(name):
            raise Unreadable("invalid domain name")
        _check_entry(entry)
    return store


def _check_entry(entry):
    if not isinstance(entry, dict) or set(entry) != ENTRY_KEYS:
        raise Unreadable("invalid entry")
    revision, destination = entry["revision"], entry["destination"]
    if type(revision) is not int or not 1 <= revision <= save_mod.MAX_REVISION:
        raise Unreadable("invalid revision")
    if entry["mode"] not in MODES or entry["connection"] not in CONNECTIONS:
        raise Unreadable("invalid mode or connection")
    if destination is None:
        if entry["mode"] == "telegram":
            raise Unreadable("telegram without a destination")
    elif destination != {"kind": "global"} and not (
            isinstance(destination, dict) and set(destination) == {"kind", "chat_id"}
            and destination["kind"] == "chat" and isinstance(destination["chat_id"], str)
            and CHAT_ID_RE.fullmatch(destination["chat_id"])):
        raise Unreadable("invalid destination")


def store_dir(state_dir):
    return Path(state_dir) / STORE_DIR


def resolve_store_dir(master_state_dir, environ=os.environ):
    """The store the alert engine reads: $INFRAGUARD_DOMAIN_NOTIFICATIONS_DIR
    (absolute, normalized; else ValueError), or store_dir() of a panel whose
    domain_state_dir is <master_state_dir>/domain-setup."""
    value = environ.get("INFRAGUARD_DOMAIN_NOTIFICATIONS_DIR")
    if value is None:
        return store_dir(Path(master_state_dir) / "domain-setup")
    if not value.startswith("/") or value.startswith("//") or os.path.normpath(value) != value:
        raise ValueError("INFRAGUARD_DOMAIN_NOTIFICATIONS_DIR must be an absolute, normalized path")
    return Path(value)


def _read_store(directory):
    """Store bytes, None when the directory or file is absent. OSError when
    either is not what it should be (symbolic links are refused)."""
    try:
        info = os.lstat(directory)
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise OSError("the notifications directory is not a directory")
    return save_mod._read_config(directory / STORE_FILE)


def _domain_listed(config_path, domain):
    """Whether domains.json lists domain; OSError or update_mod.Unreadable."""
    config = update_mod.load(save_mod._read_config(Path(config_path)))
    return config is not None and update_mod.locate(config, domain) is not None


def mask(chat_id):
    digits = chat_id.lstrip("-")
    return "***" + digits[-4:] if len(digits) >= 8 else "***"


def public(destination):
    if destination is None:
        return {"kind": None, "masked": None}
    if destination["kind"] == "global":
        return {"kind": "global", "masked": None}
    return {"kind": "chat", "masked": mask(destination["chat_id"])}


def _audit_side(entry):
    return {"mode": "inherit" if entry is None else entry["mode"],
            "destination": public(None if entry is None else entry["destination"])}


def view(domain, *, config_path, state_dir):
    """(code, entry or None) for one domain, without a lock (both files are
    only ever replaced whole). The entry holds the full chat ID: callers
    show it only through public()."""
    try:
        listed = _domain_listed(config_path, domain)
    except (OSError, update_mod.Unreadable):
        return "domains_unreadable", None
    if not listed:
        return "domain_missing", None
    try:
        store = load(_read_store(store_dir(state_dir)))
    except (OSError, Unreadable):
        return "config_unreadable", None
    return "ok", store["domains"].get(domain)


def check_settings(settings, errors):
    """Normalized settings, or None with errors on step notifications."""
    if not isinstance(settings, dict) or set(settings) != SETTINGS_KEYS:
        errors.add(STEP, "settings: exactly mode, connection and destination")
        return None
    mode, connection, destination = (settings[key] for key in ("mode", "connection", "destination"))
    action = destination.get("action") if isinstance(destination, dict) else None
    if action not in ACTIONS:
        errors.add(STEP, "settings.destination.action: keep, global or replace")
        return None
    if set(destination) != ({"action", "chat_id"} if action == "replace" else {"action"}):
        errors.add(STEP, "settings.destination: replace takes action and chat_id; "
                   "keep and global take action only")
        return None
    chat_id = destination.get("chat_id")
    checks = (
        (mode in MODES, "settings.mode: none or telegram"),
        (connection in CONNECTIONS, 'settings.connection: only "default" is available'),
        (action != "replace" or (isinstance(chat_id, str) and CHAT_ID_RE.fullmatch(chat_id)),
         'settings.destination.chat_id: a numeric chat ID written as a string, '
         'such as "-1001234567890"'),
        (mode != "none" or action == "keep",
         "settings.destination: with mode none the saved destination is kept; use keep"))
    for passed, message in checks:
        if not passed:
            errors.add(STEP, message)
    if errors.any(STEP):
        return None
    chosen = {"action": action, "chat_id": chat_id} if action == "replace" else {"action": action}
    return {"mode": mode, "connection": connection, "destination": chosen}


def _apply(action, saved):
    """The destination an action leaves (None when nothing is saved)."""
    if action["action"] == "global":
        return {"kind": "global"}
    if action["action"] == "replace":
        return {"kind": "chat", "chat_id": action["chat_id"]}
    return None if saved is None else saved["destination"]


def _digest(domain, settings):
    canonical = json.dumps({"op": OP, "domain": domain, "settings": settings},
                           separators=(",", ":"), sort_keys=True)
    return save_mod._sha256(canonical.encode("utf-8"))


def set_preferences(settings, *, domain, config_path, state_dir, actor, request_id,
                    expected_revision, now=None):
    """Save one domain's preferences. See the design note for the order."""
    actor = save_mod.check_actor(actor)
    config_path, directory = Path(config_path), store_dir(state_dir)
    errors = save_mod._errors()
    save_mod._check_request(request_id, expected_revision, errors)
    named = isinstance(domain, str) and domain_setup.DOMAIN_RE.fullmatch(domain) is not None
    if not named:
        errors.add("domain", "domain: a saved domain name, such as example.com")
    settings = check_settings(settings, errors)
    if errors.any():
        return save_mod._result("invalid", errors, code="invalid_settings", domain=domain if named
                                else None, message="The notification settings have problems; "
                                "nothing was saved.")
    now = time.time() if now is None else now
    context = (settings, _digest(domain, settings), domain, config_path, directory, actor,
               request_id, expected_revision, now, errors)
    return save_mod._transaction(
        Path(state_dir), config_path, now, domain,
        lambda _setup_journal, setup_records: _store_transaction(
            directory, now, domain,
            lambda journal, records: _locked(journal, records, setup_records, *context)))


def _ensure_dir(directory):
    try:
        os.mkdir(directory, DIR_MODE)
    except FileExistsError:
        pass
    else:
        os.chmod(directory, DIR_MODE)   # exact, whatever the umask
        fsync_directory(directory.parent)
    if not stat.S_ISDIR(os.lstat(directory).st_mode):
        raise OSError("the notifications directory is not a directory")


def _store_transaction(directory, now, name, body):
    """body(journal, records) under the notifications lock, any open intent
    resolved first. The caller already holds the domain setup lock."""
    refuse, log = save_mod._refuse, save_mod.log_error
    try:
        _ensure_dir(directory)
        lock = os.open(directory / LOCK_FILE,
                       os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as error:
        log(f"notifications lock cannot be opened: {error}")
        return refuse("unavailable", "state_unavailable", "The notifications lock cannot be opened.")
    try:
        try:
            locked = take_lock(lock, save_mod.LOCK_WAIT)
        except OSError as error:
            log(f"notifications lock cannot be taken: {error}")
            return refuse("unavailable", "state_unavailable", "The notifications lock cannot be taken.")
        if not locked:
            return refuse("busy", "busy", "Another save is in progress; try again shortly.")
        try:
            journal = save_mod._open_journal(directory, JOURNAL_FILE)
        except OSError as error:
            log(f"notifications journal cannot be opened: {error}")
            return refuse("unavailable", "audit_unavailable", "The audit journal cannot be opened.")
        try:
            try:
                records = save_mod._recover(journal, directory / STORE_FILE, now)
            except save_mod.Unconfirmed as error:
                log(f"an earlier notifications save is not yet durable: {error}")
                return refuse("pending", "commit_unconfirmed", "An earlier save could not be "
                              "confirmed yet. Retry with the same request ID.",
                              domain=name, audit="pending")
            except (OSError, ValueError) as error:
                log(f"an earlier notifications save cannot be resolved: {error}")
                return refuse("unavailable", "audit_unavailable", "An earlier save cannot be "
                              "resolved; the audit journal needs attention.")
            return body(journal, records)
        finally:
            os.close(journal)
    finally:
        os.close(lock)


def _replay(records, setup_records, request_id, digest, actor, expected_revision, domain):
    """A result for an earlier use of request_id, or None to go ahead."""
    reused = save_mod._refuse("conflict", "request_reused", REUSED, domain=domain)
    if any(record and record.get("request_id") == request_id for record in setup_records):
        return reused   # a domain create or update used it
    earlier = save_mod._previous(records, request_id)
    if earlier is None:
        return None
    same = (earlier.get("op") == OP and earlier.get("domain") == domain
            and earlier.get("actor") == actor and earlier.get("from_revision") == expected_revision
            and earlier.get("digest") == digest)
    if same and earlier["event"] == "committed":
        return save_mod._result("duplicate", domain=domain, revision=earlier.get("to_revision"),
                                audit="recorded")
    return None if same else reused   # same and aborted: it may run again


def _locked(journal, records, setup_records, settings, digest, domain, config_path, directory,
            actor, request_id, expected_revision, now, errors):
    refuse, log = save_mod._refuse, save_mod.log_error
    replayed = _replay(records, setup_records, request_id, digest, actor, expected_revision, domain)
    if replayed:
        return replayed
    try:
        listed = _domain_listed(config_path, domain)
    except (OSError, update_mod.Unreadable) as error:
        log(f"domain configuration cannot be read: {error}")
        return refuse("unavailable", "domains_unreadable",
                      "The saved domain configuration cannot be read.", domain=domain)
    if not listed:
        return refuse("conflict", "domain_missing", f"{domain} is not monitored.", domain=domain)
    path = directory / STORE_FILE
    try:
        store = load(save_mod._read_config(path))
    except (OSError, Unreadable) as error:
        log(f"notification preferences cannot be read: {error}")
        return refuse("unavailable", "config_unreadable",
                      "The saved notification preferences cannot be read.", domain=domain)
    saved = store["domains"].get(domain)
    current = 0 if saved is None else saved["revision"]
    if current != expected_revision:
        return refuse("conflict", "stale_revision", "These notification settings changed since "
                      "they were opened. Review them again.", domain=domain,
                      current_revision=current)
    destination = _apply(settings["destination"], saved)
    if settings["mode"] == "telegram" and destination is None:
        errors.add(STEP, "settings.destination: no destination is saved yet; use global or replace")
        return save_mod._result("invalid", errors, code="destination_required", domain=domain,
                                message="Choose where this domain's notifications go.",
                                current_revision=current)
    entry = {"revision": current + 1, "mode": settings["mode"],
             "connection": settings["connection"], "destination": destination}
    if saved is not None and {**saved, "revision": entry["revision"]} == entry:
        return refuse("invalid", "no_changes", "Nothing changed; the saved settings already match.",
                      domain=domain, current_revision=current)
    if current >= save_mod.MAX_REVISION:
        return refuse("unavailable", "revision_exhausted",
                      "The notification settings revision cannot be increased.")
    store["domains"][domain] = entry   # other domains stay as parsed, in order
    body = (json.dumps(store, indent=2, ensure_ascii=True) + "\n").encode("utf-8")
    if len(body) > save_mod.MAX_CONFIG_BYTES:
        errors.add("review", f"The preferences would exceed {save_mod.MAX_CONFIG_BYTES} bytes.")
        return save_mod._result("invalid", errors, code="store_full", domain=domain,
                                message="The notification preferences are full.",
                                current_revision=current)
    load(body)   # what is written must read back; Unreadable here is a bug (500)
    record = {"v": 1, "op": OP, "request_id": request_id, "actor": actor, "domain": domain,
              "digest": digest, "from_revision": current, "to_revision": entry["revision"],
              "config_sha256": save_mod._sha256(body),
              "before": _audit_side(saved), "after": _audit_side(entry)}
    return _commit(journal, path, body, record, now)


def _write_temp(path, data):
    fd, temp = tempfile.mkstemp(prefix=TEMP_PREFIX, dir=path.parent)
    try:
        os.fchmod(fd, FILE_MODE)
        _write_all(fd, data)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        save_mod._unlink(temp)
        raise
    os.close(fd)
    return Path(temp)


def _commit(journal, path, body, record, now):
    """Temporary file -> intent -> replace (durable) -> committed."""
    refuse, log = save_mod._refuse, save_mod.log_error
    domain, revision = record["domain"], record["to_revision"]
    try:
        temp = _write_temp(path, body)
    except OSError as error:
        log(f"notification preferences cannot be written: {error}")
        return refuse("unavailable", "config_unwritable",
                      "The notification preferences cannot be written.", domain=domain)
    try:
        intent = dict(record, event="intent", at=save_mod._iso(now))
        try:
            save_mod._append(journal, intent)
        except OSError as error:
            log(f"notifications audit intent not written; nothing saved: {error}")
            return refuse("unavailable", "audit_unavailable",
                          "The save could not be recorded; nothing was changed.", domain=domain)
        try:
            save_mod._replace_config(temp, path)
        except OSError as error:
            log(f"notification preferences replace not confirmed: {error}")
            return refuse("pending", "commit_unconfirmed", "The save could not be confirmed. "
                          "Retry with the same request ID.", domain=domain, audit="pending")
        try:
            save_mod._append(journal, dict(intent, event="committed", at=save_mod._iso(now),
                                           recovered=False))
        except OSError as error:
            log(f"notification preferences saved (revision {revision}), not recorded: {error}")
            return refuse("pending", "audit_pending", "Saved, but the audit record is not "
                          "complete. Retry with the same request ID.", domain=domain,
                          revision=revision, audit="pending")
        return save_mod._result("saved", domain=domain, revision=revision, audit="recorded")
    finally:
        save_mod._unlink(temp)
