"""Alerting engine (Master 0.4.0). Design: docs/architecture/alerting.md.

Each run (the infraguard-alerts timer, every 30 s):

1. Read records added since the last run: component status changes
   (diagnostics/<agent>/changes/*.jsonl, written by the receiver) and
   Agent liveness changes (events/agent-status.jsonl). A cursor keeps how
   far each file was read, so every record is handled once.
2. Update incidents: one per problem (Agent + component, Agent +
   monitored service, Agent offline, receiver not answering).
3. Queue notifications in an outbox, after the hold time, with flapping,
   reminders, silences and bursts handled. Domain availability
   notifications written by master/domain-backend.sh join the same queue
   (docs/architecture/domain-master.md).
4. Send the outbox with retries (alert_delivery in this file).

Everything is written before the cursor moves on: a crash repeats work,
and a repeated record or notification is recognised and ignored.

Runs as the infraguard-master user, never inside the receiver: a slow
notification channel must never delay Agent messages.
"""

import calendar
import fcntl
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import alert_telegram

OK, WARNING, CRITICAL = "OK", "WARNING", "CRITICAL"
RANK = {OK: 0, WARNING: 1, CRITICAL: 2}

# Monitored service states (Agent services module) as severities, as the
# Agent sets the services status since 0.3.13.
SERVICE_SEVERITY = {"RUNNING": OK, "STOPPED": CRITICAL, "FAILED": CRITICAL}

ITEM_PREFIXES = {"services": "service_", "applications": "app_"}

FLAP_WINDOW = 3600          # reopenings counted over this period
FLAP_LIMIT = 3              # reopenings in the window that mark flapping
REOPEN_WINDOW = 1800        # a problem back within 30 min reopens its incident
STABLE_AFTER = 1800         # flapping ends after 30 min without a change
GAP_THRESHOLD = 300         # report a gap longer than 5 minutes between runs
BURST_LIMIT = 20            # more notifications in one run become a summary
HISTORY_MONTHS = 3          # resolved incidents kept about 90 days
RECEIVER_FAILURES = 2       # health checks in a row before alerting
OFFLINE_AFTER = 300         # fleet liveness: offline 300 s after the last heartbeat

SEND_BUDGET = 20            # seconds per run spent sending
SEND_TIMEOUT = 10           # seconds per attempt
MAX_NOTIFICATION_AGE = 86400
RETRY_DELAYS = (30, 60, 120, 300, 600)
CONFIG_ERROR_RETRY = 3600   # a refused notification is tried again hourly

EVENT_LOG = Path("events") / "agent-status.jsonl"

# Domain monitoring: notification work queued by master/domain-backend.sh.
DOMAIN_PENDING = Path("domain") / "notifications" / "pending"
DOMAIN_EVENTS = ("opened", "escalated", "recovered")
DOMAIN_MAX_AGE = 86400      # an older domain notification is dropped, not sent
# Domains have no Agent ID: only a silence for every server ("*") covers them.
DOMAIN_SILENCE_TARGET = "domain"
EVENT_LOG_KEEP = 5


def log(level, message):
    print(f"[{level}] {message}", flush=True)


def epoch(value):
    """ISO 8601 UTC ("2026-11-20T15:42:01Z") to epoch seconds, or None."""
    try:
        return calendar.timegm(time.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None


def iso(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def clock(seconds, now):
    """"15:42 UTC", with the date when it is not today."""
    if time.strftime("%Y-%m-%d", time.gmtime(seconds)) == time.strftime("%Y-%m-%d", time.gmtime(now)):
        return time.strftime("%H:%M UTC", time.gmtime(seconds))

    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(seconds))


def duration(seconds):
    seconds = max(0, int(seconds))

    if seconds < 3600:
        return f"{max(1, seconds // 60)} min"

    if seconds < 86400:
        return f"{seconds // 3600} h {seconds % 3600 // 60} min"

    return f"{seconds // 86400} d {seconds % 86400 // 3600} h"


def severity(status):
    """A component status as a severity; anything unknown is a WARNING,
    so a check that cannot answer is never silent."""
    return status if status in RANK else WARNING


def atomic_write_json(path, data):
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, separators=(",", ":"))
            file.flush()
            os.fsync(file.fileno())

        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


# ----------------------------------------------------------------------
# What a record means: conditions
# ----------------------------------------------------------------------

def describe(component, status, metrics):
    """Short text for a component problem, with its key metric."""
    value = metrics.get("usage_percent") if isinstance(metrics, dict) else None

    if component == "disk" and value is not None:
        return f"disk / at {value}%"
    if component in ("cpu", "memory") and value is not None:
        return f"{component} at {value}%"
    if component == "clock" and isinstance(metrics, dict):
        if metrics.get("synchronized") == "no":
            return "clock not synchronised"
        if metrics.get("offset_seconds"):
            return f"clock offset {metrics['offset_seconds']} s"
    if component == "connectivity" and isinstance(metrics, dict):
        failed = [name for name in ("gateway", "dns", "internet")
                  if metrics.get(f"{name}_status") == "FAILED"]
        if failed:
            return f"connectivity: {', '.join(failed)} failed"
    if component == "processes" and isinstance(metrics, dict) and metrics.get("zombie_processes"):
        return f"processes: {metrics['zombie_processes']} zombie"

    return component


def items_of(component, metrics, recorded_items=None):
    prefix = ITEM_PREFIXES.get(component)

    if prefix is None:
        return None

    if isinstance(recorded_items, dict):
        return {str(k): str(v) for k, v in recorded_items.items()}

    if not isinstance(metrics, dict):
        return {}

    return {name[len(prefix):]: str(value) for name, value in metrics.items()
            if name.startswith(prefix)}


def conditions(component, status, metrics, recorded_items=None):
    """{key: (severity, text)} for one component result.

    Services report one condition per monitored service plus one for
    failed units elsewhere on the server, so each is its own incident.
    """
    metrics = metrics if isinstance(metrics, dict) else {}
    items = items_of(component, metrics, recorded_items)

    if items is None:
        return {component: (severity(status), describe(component, status, metrics))}

    found = {}

    for name, state in items.items():
        found[f"{component}/{name}"] = (
            SERVICE_SEVERITY.get(state, WARNING),
            f"service {name} {state.lower().replace('_', ' ')}",
        )

    if component == "services":
        try:
            failed = int(metrics.get("failed_services", 0))
        except (TypeError, ValueError):
            failed = 0

        found[component] = (CRITICAL if failed > 0 else OK, f"{failed} failed systemd unit(s)")
    else:
        found[component] = (OK, component)

    return found


# ----------------------------------------------------------------------
# Engine
# ----------------------------------------------------------------------

class AlertEngine:

    def __init__(self, state_dir, settings, now=None, health_url=None):
        self.state_dir = Path(state_dir)
        self.root = self.state_dir / "alerts"
        self.settings = settings
        self.now = time.time() if now is None else now
        self.health_url = health_url
        self.pending = []       # notifications queued in this run
        self.hostnames = {}
        self.incidents = {}     # id -> incident (open, or resolved < 30 min ago)
        self.changed = set()    # incident IDs to save
        self.silences = []
        self.domain_handled = []  # pending domain files queued in this run

    # -- paths -----------------------------------------------------------

    @property
    def open_dir(self):
        return self.root / "incidents" / "open"

    @property
    def history_dir(self):
        return self.root / "incidents" / "history"

    def outbox(self, channel):
        return self.root / "outbox" / channel

    # -- run -------------------------------------------------------------

    def run(self):
        for directory in (self.open_dir, self.history_dir,
                          *(self.outbox(c) for c in self.settings.channels)):
            directory.mkdir(mode=0o750, parents=True, exist_ok=True)

        lock = open(self.root / "run.lock", "a")

        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log("WARN", "Previous alerting run still active; skipped.")
                return 0

            return self._run_locked()
        finally:
            lock.close()

    def _run_locked(self):
        state = read_json(self.root / "state.json", {})
        cursor_path = self.root / "cursor.json"
        first_run = not cursor_path.exists()
        cursor = read_json(cursor_path, {"files": {}})

        self._load_incidents()
        self._load_silences()

        last_run = state.get("last_run")

        if isinstance(last_run, (int, float)) and self.now - last_run > GAP_THRESHOLD:
            self._notify_text(
                f"gap-{int(last_run)}",
                f"[MASTER] Alerting was not running from {clock(last_run, self.now)} "
                f"to {clock(self.now, self.now)} ({duration(self.now - last_run)}). "
                "Changes from that time arrive as results reported late.",
            )

        if first_run:
            self._bootstrap(cursor)
        else:
            self._read_events(cursor)
            self._read_changes(cursor)

        self._check_receiver(state)
        self._due()
        self._read_domain_notifications()
        self._flush_pending()
        self._remove_domain_handled()
        self._save_incidents()
        self._housekeeping()

        state["last_run"] = self.now
        atomic_write_json(self.root / "state.json", state)
        atomic_write_json(cursor_path, cursor)

        delivery = AlertDelivery(self.root, self.settings, state, self.now)
        delivery.send_all()
        atomic_write_json(self.root / "state.json", state)

        ping_heartbeat(self.settings.heartbeat_url, state)
        atomic_write_json(self.root / "state.json", state)
        return 0

    # -- incidents on disk ----------------------------------------------

    def _load_incidents(self):
        for path in sorted(self.open_dir.glob("*.json")):
            try:
                incident = json.loads(path.read_text(encoding="utf-8"))
                self.incidents[incident["id"]] = incident
            except (OSError, ValueError, KeyError) as error:
                log("ERROR", f"Unreadable incident file {path.name}: {error}")

    def _save_incidents(self):
        for incident_id in sorted(self.changed):
            incident = self.incidents.get(incident_id)

            if incident is not None:
                atomic_write_json(self.open_dir / f"{incident_id}.json", incident)

    def _housekeeping(self):
        """Move incidents resolved over 30 minutes ago (and not flapping)
        to the monthly history; delete history older than 3 months."""
        for incident in list(self.incidents.values()):
            if (incident["state"] == "resolved" and not incident.get("flapping")
                    and self.now - incident["resolved_at"] >= REOPEN_WINDOW):
                month = time.strftime("%Y-%m", time.gmtime(incident["resolved_at"]))
                line = json.dumps(incident, separators=(",", ":")) + "\n"
                fd = os.open(self.history_dir / f"{month}.jsonl",
                             os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)
                try:
                    os.write(fd, line.encode("utf-8"))
                finally:
                    os.close(fd)

                (self.open_dir / f"{incident['id']}.json").unlink(missing_ok=True)
                del self.incidents[incident["id"]]

        year, month = time.gmtime(self.now)[:2]
        index = year * 12 + month - 1 - HISTORY_MONTHS

        for path in self.history_dir.glob("*.jsonl"):
            try:
                file_year, file_month = (int(part) for part in path.stem.split("-"))
            except ValueError:
                continue

            if file_year * 12 + file_month - 1 < index:
                path.unlink(missing_ok=True)

    def _by_key(self, key):
        """The incident for this key that is open, or resolved recently."""
        found = None

        for incident in self.incidents.values():
            if incident["key"] == key:
                if incident["state"] == "open":
                    return incident
                found = incident

        return found

    # -- silences --------------------------------------------------------

    def _load_silences(self):
        data = read_json(self.root / "silences.json", {})
        silences = data.get("silences", []) if isinstance(data, dict) else []

        for silence in silences:
            if isinstance(silence, dict):
                until = epoch(silence.get("until"))
                if until and until > self.now:
                    self.silences.append((str(silence.get("agent_id", "")), until))

    def _silenced(self, agent_id):
        return any(target in ("*", agent_id) for target, _ in self.silences)

    # -- reading sources ------------------------------------------------

    def _hostname(self, agent_id):
        if agent_id == "master":
            return self.settings.master_name

        if agent_id not in self.hostnames:
            try:
                record = json.loads((self.state_dir / "registry" / agent_id).read_text(encoding="utf-8"))
                self.hostnames[agent_id] = str(record.get("hostname") or agent_id[:8])
            except (OSError, ValueError):
                self.hostnames[agent_id] = agent_id[:8]

        return self.hostnames[agent_id]

    @staticmethod
    def _read_from(path, offset):
        """Complete lines after `offset`; returns (lines, new offset). A
        last line still being written (no newline yet) is left for the
        next run."""
        with open(path, "rb") as file:
            file.seek(offset)
            data = file.read()

        end = data.rfind(b"\n") + 1
        return data[:end].splitlines(), offset + end

    def _read_file(self, cursor, path, apply):
        key = str(path.relative_to(self.state_dir))

        try:
            stat = path.stat()
        except FileNotFoundError:
            cursor["files"].pop(key, None)
            return

        entry = cursor["files"].get(key)
        offset = entry["offset"] if entry and entry.get("inode") == stat.st_ino else 0

        if offset > stat.st_size:
            offset = 0

        if offset == stat.st_size:
            cursor["files"][key] = {"inode": stat.st_ino, "offset": offset}
            return

        lines, offset = self._read_from(path, offset)

        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                log("ERROR", f"Skipped unreadable line in {key}.")
                continue

            if isinstance(record, dict):
                apply(record)

        cursor["files"][key] = {"inode": stat.st_ino, "offset": offset}

    def _read_events(self, cursor):
        """Liveness events. The receiver rotates the log by renaming it
        to .1, .2, ...: the rest of a renamed file is read first."""
        path = self.state_dir / EVENT_LOG
        key = str(EVENT_LOG)
        entry = cursor["files"].get(key)

        try:
            current_inode = path.stat().st_ino
        except FileNotFoundError:
            current_inode = None

        if entry and entry.get("inode") != current_inode:
            for index in range(1, EVENT_LOG_KEEP + 1):
                rotated = Path(f"{path}.{index}")
                try:
                    if rotated.stat().st_ino == entry["inode"]:
                        lines, _ = self._read_from(rotated, entry["offset"])
                        for line in lines:
                            try:
                                record = json.loads(line)
                            except ValueError:
                                continue
                            if isinstance(record, dict):
                                self._apply_event(record)
                        break
                except FileNotFoundError:
                    continue

            cursor["files"].pop(key, None)

        if current_inode is not None:
            self._read_file(cursor, path, self._apply_event)

    def _read_changes(self, cursor):
        diagnostics = self.state_dir / "diagnostics"
        seen = set()

        if diagnostics.is_dir():
            for agent_dir in sorted(diagnostics.iterdir()):
                changes = agent_dir / "changes"

                if not changes.is_dir():
                    continue

                for path in sorted(changes.glob("*.jsonl")):
                    seen.add(str(path.relative_to(self.state_dir)))
                    self._read_file(cursor, path, self._apply_change)

        # Forget files the receiver has expired.
        for key in list(cursor["files"]):
            if key.startswith("diagnostics/") and key not in seen:
                del cursor["files"][key]

    def _bootstrap(self, cursor):
        """First run: open incidents for what is wrong now (latest
        results, offline Agents) instead of replaying 7 days of history,
        then start reading every file from its end."""
        found = 0
        diagnostics = self.state_dir / "diagnostics"

        if diagnostics.is_dir():
            for agent_dir in sorted(diagnostics.iterdir()):
                for path in sorted((agent_dir / "latest").glob("*.json")):
                    try:
                        snapshot = json.loads(path.read_text(encoding="utf-8"))
                        result = snapshot["result"]
                    except (OSError, ValueError, KeyError, TypeError):
                        continue

                    found += self._apply_result(
                        agent_dir.name, result.get("component", path.stem),
                        result.get("status"), result.get("metrics"), None,
                        epoch(result.get("timestamp")) or self.now, False,
                    )

                changes = agent_dir / "changes"
                for path in sorted(changes.glob("*.jsonl")) if changes.is_dir() else []:
                    stat = path.stat()
                    cursor["files"][str(path.relative_to(self.state_dir))] = {
                        "inode": stat.st_ino, "offset": stat.st_size}

        registry = self.state_dir / "registry"

        if registry.is_dir():
            for record_path in sorted(registry.iterdir()):
                try:
                    record = json.loads(record_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue

                if (isinstance(record, dict) and record.get("agent_id") == record_path.name
                        and record.get("agent_status") == "offline"):
                    self._update(record_path.name, "liveness", CRITICAL, "no heartbeat",
                                 epoch(record.get("last_seen")) or self.now, False)
                    found += 1

        events = self.state_dir / EVENT_LOG
        if events.exists():
            stat = events.stat()
            cursor["files"][str(EVENT_LOG)] = {"inode": stat.st_ino, "offset": stat.st_size}

        log("INFO", f"Alerting started: {found} open problem(s) found in the current state.")

    # -- applying records -------------------------------------------------

    def _apply_event(self, record):
        if record.get("event_type") != "agent_status_changed":
            return

        agent_id = str(record.get("agent_id", ""))
        when = epoch(record.get("timestamp")) or self.now
        new_status = record.get("new_status")

        if new_status == "offline":
            # The offline decision comes 300 s (plus up to one 30 s
            # liveness run) after the last heartbeat. The incident starts
            # at the last heartbeat, so "no heartbeat since" and the
            # offline duration are right (lab, Master 0.4.0: both were
            # about 5 minutes late).
            self._update(agent_id, "liveness", CRITICAL, "no heartbeat",
                         self._last_heartbeat(agent_id, when), False)
        elif new_status == "online":
            self._update(agent_id, "liveness", OK, "heartbeat", when, False)

    def _last_heartbeat(self, agent_id, offline_at):
        """Time of the heartbeat before an offline decision: last_seen
        from the registry when it is not later than the decision (a later
        one means the Agent has already come back), else the decision
        minus 300 s. No lower bound: if fleet liveness itself was
        stopped, the decision can come long after the last heartbeat."""
        try:
            record = json.loads((self.state_dir / "registry" / agent_id).read_text(encoding="utf-8"))
            last_seen = epoch(record.get("last_seen"))
        except (OSError, ValueError, AttributeError):
            last_seen = None

        if last_seen is not None and last_seen <= offline_at:
            return last_seen

        return offline_at - OFFLINE_AFTER

    def _offline(self, agent_id):
        return any(incident["agent_id"] == agent_id and incident["kind"] == "liveness"
                   and incident["state"] == "open" for incident in self.incidents.values())

    def _apply_change(self, record):
        component = record.get("component")
        when = epoch(record.get("timestamp")) or epoch(record.get("recorded_at")) or self.now

        if not isinstance(component, str):
            return

        self._apply_result(
            str(record.get("agent_id", "")), component, record.get("new_status"),
            record.get("metrics"), record.get("new_items"), when,
            record.get("delivery") == "delayed",
        )

    def _apply_result(self, agent_id, component, status, metrics, items, when, late):
        """Apply one component result; return how many problems it shows."""
        found = conditions(component, status, metrics, items)
        problems = 0

        for key, (level, text) in found.items():
            self._update(agent_id, key, level, text, when, late)
            problems += level != OK

        # A monitored service removed from the list is no longer a problem.
        if component in ITEM_PREFIXES:
            for incident in list(self.incidents.values()):
                if (incident["agent_id"] == agent_id and incident["state"] == "open"
                        and incident["key"].startswith(f"{agent_id}/{component}/")
                        and incident["key"][len(agent_id) + 1:] not in found):
                    self._resolve(incident, when, late, removed=True)

        return problems

    def _update(self, agent_id, key, level, text, when, late):
        full_key = f"{agent_id}/{key}"
        incident = self._by_key(full_key)

        if level == OK:
            if incident and incident["state"] == "open":
                self._resolve(incident, when, late)
            return

        if incident and incident["state"] == "open":
            if when < incident["changed_at"]:
                return  # older than what the incident already shows

            # The same severity again (for example cron still stopped in a
            # record caused by another service) changes nothing: the hold
            # time keeps counting from when the problem started.
            if level != incident["severity"]:
                raised = RANK[level] > RANK[incident["severity"]]
                incident["severity"] = level
                incident["changed_at"] = when

                if RANK[level] > RANK[incident.get("peak", level)]:
                    incident["peak"] = level

                if raised and incident["notified"] and not incident.get("flapping"):
                    self._notify(incident, "escalated",
                                 f"[{level}] {self._hostname(agent_id)}: {text} "
                                 f"(problem since {clock(incident['opened_at'], self.now)})")
                    incident["notified_severity"] = level

            if incident["text"] != text:
                incident["text"] = text

            self.changed.add(incident["id"])
            return

        if incident and incident["state"] == "resolved" and when - incident["resolved_at"] <= REOPEN_WINDOW:
            self._reopen(incident, level, text, when, late)
            return

        incident = {
            "id": uuid.uuid4().hex,
            "key": full_key,
            "agent_id": agent_id,
            "kind": key,
            "state": "open",
            "severity": level,
            "peak": level,
            "text": text,
            "opened_at": when,
            "changed_at": when,
            "late": late,
            "notified": False,
            "notified_severity": None,
            "last_notified_at": None,
            "acknowledged": False,
            "flapping": False,
            "reopen_times": [],
            "seq": 0,
        }
        self.incidents[incident["id"]] = incident
        self.changed.add(incident["id"])

    def _reopen(self, incident, level, text, when, late):
        # A new episode of the same problem: hold and durations count
        # from now; first_opened_at keeps when it first appeared.
        incident.setdefault("first_opened_at", incident["opened_at"])
        incident.update(state="open", severity=level, peak=level, text=text, opened_at=when,
                        changed_at=when, late=late, notified=False)
        incident.pop("resolved_at", None)
        # An acknowledgement covers one episode (operator contract): the
        # new one is unacknowledged and gets reminders again. The audit
        # log keeps the earlier acknowledgement.
        incident["acknowledged"] = False
        incident.pop("acknowledged_at", None)
        incident.pop("acknowledged_by", None)
        incident["reopen_times"] = [t for t in incident["reopen_times"]
                                    if when - t <= FLAP_WINDOW] + [when]
        self.changed.add(incident["id"])

        if len(incident["reopen_times"]) >= FLAP_LIMIT and not incident["flapping"]:
            incident["flapping"] = True
            self._notify(incident, "flapping",
                         f"[FLAPPING] {self._hostname(incident['agent_id'])}: "
                         f"{self._subject(incident)} changed state "
                         f"{len(incident['reopen_times'])} times in the last hour. Further changes "
                         "are not sent until it is stable for 30 min.")

    def _resolve(self, incident, when, late, removed=False):
        incident["state"] = "resolved"
        incident["resolved_at"] = when
        incident["changed_at"] = when
        self.changed.add(incident["id"])
        host = self._hostname(incident["agent_id"])
        subject = self._subject(incident)

        if incident.get("flapping"):
            return

        if incident["notified"]:
            if removed:
                text = f"[RESOLVED] {host}: {subject} is no longer monitored"
            elif incident["kind"] == "liveness":
                text = (f"[ONLINE] {host}: heartbeat back at {clock(when, self.now)} "
                        f"(offline {duration(when - incident['opened_at'])})")
            else:
                text = (f"[RESOLVED] {host}: {subject} back to OK at {clock(when, self.now)} "
                        f"(lasted {duration(when - incident['opened_at'])})")
            if late:
                text += " - reported late"
            self._notify(incident, "resolved", text)
        elif not removed:
            # Not sent yet, and already over. Sent once, with both times,
            # when it was reported late (the Master was unreachable) or
            # lasted at least its hold time; only a short WARNING stays
            # silent. A CRITICAL (hold 0) is therefore never lost, even
            # when it began and ended between two runs, for example
            # during a Master outage under 5 minutes, whose results are
            # not marked delayed (lab, Master 0.4.0 round 2).
            peak = incident.get("peak", incident["severity"])
            lasted = when - incident["opened_at"]
            span = f"{clock(incident['opened_at'], self.now)} to {clock(when, self.now)}"

            if incident["late"] or late:
                self._notify(incident, "late",
                             f"[REPORTED LATE] {host}: {incident['text']} {peak} {span} "
                             "(resolved; the Master was unreachable)")
            elif lasted >= self._hold(peak):
                if incident["kind"] == "liveness":
                    text = (f"[OFFLINE] {host}: no heartbeat {span} ({duration(lasted)}), "
                            "already back online")
                else:
                    text = (f"[{peak}] {host}: {incident['text']} {span} ({duration(lasted)}), "
                            "already back to OK")
                self._notify(incident, "over", text)

    def _hold(self, level):
        return self.settings.critical_hold if level == CRITICAL else self.settings.warning_hold

    @staticmethod
    def _subject(incident):
        kind = incident["kind"]

        if kind == "liveness":
            return "heartbeat"
        if "/" in kind:
            component, item = kind.split("/", 1)
            return f"service {item}" if component == "services" else f"{component} {item}"
        return kind

    # -- receiver health --------------------------------------------------

    def _check_receiver(self, state):
        if not self.health_url:
            return

        try:
            with urllib.request.urlopen(self.health_url, timeout=5) as response:
                healthy = response.status == 200
        except (urllib.error.URLError, OSError, ValueError):
            healthy = False

        failures = 0 if healthy else state.get("receiver_failures", 0) + 1
        state["receiver_failures"] = failures

        if healthy:
            self._update("master", "receiver", OK, "receiver", self.now, False)
        elif failures >= RECEIVER_FAILURES:
            self._update("master", "receiver", CRITICAL,
                         "Master receiver not responding", self.now, False)

    # -- due notifications ------------------------------------------------

    def _due(self):
        for incident in list(self.incidents.values()):
            host = self._hostname(incident["agent_id"])

            if incident.get("flapping"):
                if self.now - incident["changed_at"] >= STABLE_AFTER:
                    incident["flapping"] = False
                    incident["reopen_times"] = []
                    self.changed.add(incident["id"])
                    now_state = (f"still {incident['severity']}" if incident["state"] == "open"
                                 else "OK")
                    if self._notify(incident, "stable",
                                    f"[STABLE] {host}: {self._subject(incident)} has been "
                                    f"{now_state} for 30 min"):
                        incident["notified"] = incident["state"] == "open"
                continue

            if incident["state"] != "open":
                continue

            if not incident["notified"]:
                hold = 0 if incident["late"] else self._hold(incident["severity"])

                if self.now - incident["opened_at"] < hold:
                    continue

                if incident["kind"] == "liveness":
                    text = f"[OFFLINE] {host}: no heartbeat since {clock(incident['opened_at'], self.now)}"
                else:
                    text = (f"[{incident['severity']}] {host}: {incident['text']} "
                            f"since {clock(incident['opened_at'], self.now)}")
                if incident["late"]:
                    text = "[REPORTED LATE] " + text + " (the Master was unreachable)"

                if self._notify(incident, "open", text):
                    incident["notified"] = True
                    incident["notified_severity"] = incident["severity"]
                    incident["last_notified_at"] = self.now
                    self.changed.add(incident["id"])

            elif (self.settings.reminder_interval and not incident.get("acknowledged")
                    and self.now - (incident["last_notified_at"] or self.now)
                    >= self.settings.reminder_interval):
                if self._notify(incident, "reminder",
                                f"[STILL {incident['severity']}] {host}: {incident['text']} "
                                f"since {clock(incident['opened_at'], self.now)} "
                                f"({duration(self.now - incident['opened_at'])})"):
                    incident["last_notified_at"] = self.now
                    self.changed.add(incident["id"])

    # -- notifications ----------------------------------------------------

    def _notify(self, incident, event, text):
        """Queue a notification for an incident. False when it is not
        sent (no channel, the Agent is silenced, or it is offline): the
        incident then stays un-notified and is sent once that changes.

        While a server is offline, its OFFLINE alert says what matters;
        new problems, escalations and reminders for its components wait
        until it is back, and are sent then if still open."""
        if not self.settings.channels or self._silenced(incident["agent_id"]):
            return False

        if (event in ("open", "escalated", "reminder") and incident["kind"] != "liveness"
                and self._offline(incident["agent_id"])):
            return False

        incident["seq"] += 1
        self.changed.add(incident["id"])
        self.pending.append((f"{incident['id']}-{incident['seq']}-{event}",
                             f"{incident['key']} {event}", text))
        return True

    def _read_domain_notifications(self):
        """Queue the domain backend's notifications, oldest first.

        They wait in domain/notifications/pending while no channel is set
        or every server is silenced ("*"), as Agent incidents wait; the
        backend keeps at most 200. Files are removed only after
        _flush_pending has written them to the outbox; its check by ID
        stops a crash in between from queuing one twice."""
        self.domain_handled = []

        if not self.settings.channels or self._silenced(DOMAIN_SILENCE_TARGET):
            return

        for path in sorted((self.state_dir / DOMAIN_PENDING).glob("[0-9]*.json")):
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                item = None

            valid = (isinstance(item, dict) and item.get("event") in DOMAIN_EVENTS
                     and isinstance(item.get("incident_id"), str) and item["incident_id"]
                     and isinstance(item.get("text"), str) and item["text"]
                     and isinstance(item.get("created"), (int, float)))

            if not valid:
                log("ERROR", f"domain: unreadable notification {path.name} removed.")
                path.unlink(missing_ok=True)
                continue

            if self.now - item["created"] > DOMAIN_MAX_AGE:
                log("WARN", f"domain: {item['incident_id']} {item['event']} dropped, "
                            "older than 24 h.")
                path.unlink(missing_ok=True)
                continue

            safe = re.sub(r"[^a-z0-9.-]", "_", f"{item['incident_id']}-{item['event']}")
            self.pending.append((f"domain-{safe}",
                                 f"domain {item['incident_id']} {item['event']}",
                                 item["text"][:1000]))
            self.domain_handled.append(path)

    def _remove_domain_handled(self):
        for path in self.domain_handled:
            path.unlink(missing_ok=True)

        self.domain_handled = []

    def _notify_text(self, notification_id, text):
        if self.settings.channels:
            self.pending.append((notification_id, notification_id, text))

    def _flush_pending(self):
        """Write this run's notifications to every channel's outbox. More
        than BURST_LIMIT become one summary (a whole fleet going offline
        must not flood the chat). Names are fixed per notification, so a
        run repeated after a crash cannot queue one twice."""
        if not self.pending:
            return

        if len(self.pending) > BURST_LIMIT:
            shown = [text for _, _, text in self.pending[:15]]
            more = len(self.pending) - len(shown)
            ids = [nid for nid, _, _ in self.pending]
            summary_id = "summary-" + uuid.uuid5(uuid.NAMESPACE_OID, ",".join(ids)).hex
            text = (f"[SUMMARY] {len(self.pending)} alerts at {clock(self.now, self.now)}:\n"
                    + "\n".join(shown) + (f"\n... and {more} more" if more else ""))
            entries = [(summary_id, f"summary of {len(self.pending)}", text)]
        else:
            entries = self.pending

        prefix = f"{self.settings.master_name} " if self.settings.master_name else ""

        for channel in self.settings.channels:
            directory = self.outbox(channel)

            # Name = time of the run, position in the run, ID: sorting the
            # names gives the order the notifications were queued in.
            for position, (notification_id, label, text) in enumerate(entries):
                if any(directory.glob(f"*-{notification_id}.json")):
                    continue

                name = f"{int(self.now * 1000):015d}-{position:04d}-{notification_id}.json"
                atomic_write_json(directory / name, {
                    "id": notification_id,
                    "label": label,
                    "text": prefix + text,
                    "created": self.now,
                    "attempts": 0,
                    "next_attempt": self.now,
                })

        self.pending = []


# ----------------------------------------------------------------------
# Delivery
# ----------------------------------------------------------------------

class AlertDelivery:
    """Send each channel's outbox, oldest first, within a time budget.

    A failure stops that channel for this run, so notifications are never
    sent out of order. Retries back off (30 s up to 10 min); a refusal
    that retrying cannot fix (wrong chat, bot removed) is logged once and
    tried hourly; anything older than 24 hours is dropped with an ERROR.
    """

    def __init__(self, root, settings, state, now):
        self.root = Path(root)
        self.settings = settings
        self.state = state
        self.now = now
        self.started = time.monotonic()

    def send_all(self):
        for channel in self.settings.channels:
            self._send_channel(channel)

    def _send(self, channel, text):
        if channel == "telegram":
            alert_telegram.send_message(self.settings.telegram_token,
                                        self.settings.telegram_chat_id, text,
                                        timeout=SEND_TIMEOUT)
        else:
            raise alert_telegram.TelegramError(f"Unknown channel {channel}", retryable=False)

    def _send_channel(self, channel):
        directory = self.root / "outbox" / channel
        channels_state = self.state.setdefault("channels", {})
        channel_state = channels_state.setdefault(channel, {})

        for path in sorted(directory.glob("*.json")):
            if time.monotonic() - self.started > SEND_BUDGET:
                return

            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                log("ERROR", f"{channel}: unreadable notification {path.name} removed.")
                path.unlink(missing_ok=True)
                continue

            if self.now - item.get("created", self.now) > MAX_NOTIFICATION_AGE:
                log("ERROR", f"{channel}: dropped {item.get('label')} after 24 h of failed delivery.")
                path.unlink(missing_ok=True)
                continue

            if item.get("next_attempt", 0) > self.now:
                return  # keep order: nothing newer goes first

            try:
                self._send(channel, item["text"])
            except alert_telegram.TelegramError as error:
                self._failed(channel, channel_state, path, item, error)
                return

            path.unlink(missing_ok=True)
            log("INFO", f"{channel}: sent {item.get('label')}")

            if channel_state.pop("failing_since", None) is not None:
                channel_state.pop("config_error", None)
                log("INFO", f"{channel}: delivery restored.")

    def _failed(self, channel, channel_state, path, item, error):
        item["attempts"] = item.get("attempts", 0) + 1

        if error.retryable:
            delay = error.retry_after or RETRY_DELAYS[min(item["attempts"], len(RETRY_DELAYS)) - 1]
        else:
            delay = CONFIG_ERROR_RETRY

        item["next_attempt"] = self.now + delay
        atomic_write_json(path, item)

        if not error.retryable:
            if channel_state.get("config_error") != error.description:
                channel_state["config_error"] = error.description
                hint = ""
                if error.migrate_to:
                    hint = (f" The group is now a supergroup with chat ID {error.migrate_to};"
                            " run: sudo infraguard-alerts setup")
                elif error.status in (400, 401, 403, 404):
                    hint = " Check the bot token and group: sudo infraguard-alerts setup"
                log("ERROR", f"{channel}: {error.description}.{hint} Retrying hourly.")
        elif "failing_since" not in channel_state:
            log("WARN", f"{channel}: delivery failing: {error.description}. Retrying; next log when it recovers.")

        channel_state.setdefault("failing_since", self.now)


def ping_heartbeat(url, state):
    """Call the outside monitor (D4). Failures are logged once, at start
    and recovery; they cannot raise an alert, the monitor is the alert."""
    if not url:
        return

    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            ok = 200 <= response.status < 300
    except (urllib.error.URLError, OSError, ValueError):
        ok = False

    if ok and state.pop("heartbeat_failing", False):
        log("INFO", "Outside heartbeat monitor reachable again.")
    elif not ok and not state.get("heartbeat_failing"):
        state["heartbeat_failing"] = True
        log("WARN", "Outside heartbeat monitor not reachable (ALERT_HEARTBEAT_URL).")
