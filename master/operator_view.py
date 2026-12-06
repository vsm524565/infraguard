"""Operator read projections (roadmap step 2, read-only slice).

Turns the Master's state files into the JSON the operator API returns:
the fleet (registry, latest diagnostics, change log) and incidents (the
alerting state). Read-only: nothing here writes a file. The API in
operator_api.py and the CLI in infraguard_operator.py are thin layers on
these functions, so the CLI, the API and the later web UI show the same
data. Contract: docs/architecture/operator-api.md.

Projections list their fields explicitly: raw registry records (with the
Agent's public key) and alerting settings (with the bot token) are never
passed through.
"""

import base64
import binascii
import calendar
import hashlib
import json
import time
import uuid
from pathlib import Path

API_VERSION = "1"
DEFAULT_PAGE = 100
MAX_PAGE = 500
DEFAULT_CHANGES = 20
MAX_CHANGES = 100
HISTORY_MONTHS = 3                # matches the alert engine's retention
SEVERITY_RANK = {"OK": 0, "WARNING": 1, "CRITICAL": 2}


class ViewError(Exception):
    """A request the projections cannot answer.

    code is the stable error code in the API ("not_found",
    "invalid_request", "state_unavailable"); status the HTTP status.
    """

    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def not_found(what):
    return ViewError(404, "not_found", f"{what} not found.")


def invalid(message):
    return ViewError(400, "invalid_request", message)


def unavailable():
    return ViewError(503, "state_unavailable", "Master state cannot be read.")


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------

def iso(epoch):
    if epoch is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def parse_iso(value):
    if not isinstance(value, str):
        return None
    try:
        return calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None


def text(value, limit=255):
    """A printable string field, or None; anything else is dropped."""
    if not isinstance(value, str) or not value or len(value) > limit:
        return None
    return value if value.isprintable() else None


def valid_agent_id(value):
    try:
        return str(uuid.UUID(value)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def _actor(actor):
    """A recorded actor, {"uid", "user"}, or None when not well formed."""
    if not isinstance(actor, dict) or not isinstance(actor.get("uid"), int) or isinstance(actor.get("uid"), bool):
        return None
    user = actor.get("user")
    return {"uid": actor["uid"], "user": user if isinstance(user, str) else None}


def acknowledged_by(raw):
    """The recorded actor of an acknowledgement, {"uid", "user"}, or None."""
    return _actor(raw.get("acknowledged_by")) if raw.get("acknowledged") else None


def is_closed(raw):
    """True when an operator closed this occurrence: closed_at is a time
    (the alert engine applies the same rule)."""
    value = raw.get("closed_at")
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def closed_by(raw):
    return _actor(raw.get("closed_by")) if is_closed(raw) else None


def close_reason(raw):
    reason = raw.get("close_reason") if is_closed(raw) else None
    return reason if isinstance(reason, str) else None


MUTE_MINUTES = (5, 1440)   # a silence lasts 5 minutes to 24 hours
MUTE_FIELDS = ("mute_until", "muted_at", "muted_by", "mute_reason", "mute_minutes")
REASON_MAX = 160           # code points of a stored close or silence reason
UID_MAX = 2 ** 32 - 1      # a Linux user ID


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def stored_reason(value):
    """True for a reason as the operator actions store it: printable
    (str.isprintable()), already trimmed of spaces, 1 to REASON_MAX code
    points (operator_actions.normalize_reason)."""
    return (isinstance(value, str) and value.isprintable() and value == value.strip(" ")
            and 1 <= len(value) <= REASON_MAX)


def _mute_actor(actor):
    """The recorded actor of a silence, {"uid", "user"}, or None unless
    it is exactly as the action writes it: a user ID in range and a user
    name that is a string or null."""
    if not isinstance(actor, dict):
        return None
    uid, user = actor.get("uid"), actor.get("user")
    if not isinstance(uid, int) or isinstance(uid, bool) or not 0 <= uid <= UID_MAX:
        return None
    if user is not None and not isinstance(user, str):
        return None
    return {"uid": uid, "user": user}


def mute_of(raw, now):
    """The operator's silence of this occurrence while it is in force:
    {"until", "muted_at" (epoch), "muted_by", "reason", "minutes"}, or None.

    The one rule for the view, the silence action and the alert engine
    (alert_engine.muted): all five fields as the action writes them
    (MUTE_FIELDS), 5 to 1440 whole minutes, the expiry equal to the start
    plus the duration, and the start no later than now and the expiry
    later than now. Both times are therefore within 24 hours of now:
    an extreme, non-finite or future value is not a silence, so the
    notification is sent and every time can be formatted (iso)."""
    if not isinstance(raw, dict) or not _number(now) or not now == now:
        return None
    until, at, minutes = raw.get("mute_until"), raw.get("muted_at"), raw.get("mute_minutes")
    reason, actor = raw.get("mute_reason"), _mute_actor(raw.get("muted_by"))
    if not (_number(until) and _number(at) and isinstance(minutes, int) and not isinstance(minutes, bool)
            and MUTE_MINUTES[0] <= minutes <= MUTE_MINUTES[1]
            and at <= now < until                     # false for NaN; bounds both times
            and abs(until - at - minutes * 60) < 0.001
            and stored_reason(reason) and actor is not None):
        return None
    return {"until": until, "muted_at": at, "muted_by": actor, "reason": reason, "minutes": minutes}


def incident_silence(raw, now):
    """The API's incident_silence: the mute in force on an active
    occurrence, with UTC times, or None."""
    mute = mute_of(raw, now) if raw.get("state") == "open" else None
    if mute is None:
        return None
    return {"until": iso(mute["until"]), "muted_at": iso(mute["muted_at"]), "muted_by": mute["muted_by"],
            "reason": mute["reason"], "minutes": mute["minutes"]}


def condition_of(raw):
    return "active" if raw.get("state") == "open" else "recovered"


def lifecycle_of(raw):
    """The operator's handling: closed takes precedence over acknowledged."""
    if is_closed(raw):
        return "closed"
    return "acknowledged" if raw.get("acknowledged") else "open"


def valid_incident_id(value):
    return isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value)


def page_limit(value, default=DEFAULT_PAGE, maximum=MAX_PAGE, name="limit"):
    """A page size from a query string: ASCII digits only. str.isdigit()
    alone also accepts characters such as "²" (which int() rejects) and
    non-ASCII digits such as "١" (which int() accepts)."""
    if value is None:
        return default
    if (not isinstance(value, str) or not value.isascii() or not value.isdigit()
            or len(value) > 6 or not 1 <= int(value) <= maximum):
        raise invalid(f"{name} must be a whole number from 1 to {maximum}.")
    return int(value)


def encode_cursor(key):
    raw = json.dumps(key, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(value, types):
    """The sort key a cursor stands for. `types` gives the type of each
    field in the list's sort key, so a cursor from another list, or a
    made-up one, is refused here instead of failing the comparison."""
    if value is None:
        return None
    try:
        padded = value + "=" * (-len(value) % 4)
        key = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (ValueError, binascii.Error, UnicodeError):
        raise invalid("cursor is not valid.")
    # bool is a subclass of int; a JSON true is never a valid field.
    if (not isinstance(key, list) or len(key) != len(types)
            or any(type(field) is not kind for field, kind in zip(key, types))):
        raise invalid("cursor is not valid.")
    return key


def paginate(items, key, limit, cursor):
    """Items sorted by `key`, the page after `cursor`, and the next cursor."""
    items = sorted(items, key=key)
    if cursor is not None:
        items = [item for item in items if key(item) > tuple(cursor)]
    page = items[:limit]
    next_cursor = encode_cursor(list(key(page[-1]))) if len(items) > limit else None
    return page, next_cursor


def read_json(path):
    """Parsed JSON, or None for a missing or damaged file."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None  # absent (or removed meanwhile) or damaged: skipped
    except OSError:
        raise unavailable()


def read_record(path, agent_id):
    """An Agent's registry record, or None when there is none.

    Fails closed: a record at a valid Agent ID that cannot be read, is
    not JSON, or is not a JSON object is 503, never skipped or 404, so
    an enrolled server cannot silently vanish from the fleet. A record
    removed after the directory was listed is simply absent."""
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        record = None
    if not isinstance(record, dict):
        raise ViewError(503, "state_unavailable", f"The registry record of Agent {agent_id} cannot be read.")
    return record


def read_bytes(path):
    """File contents, or None when absent; 503 when it cannot be read."""
    try:
        return Path(path).read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        raise unavailable()


def list_dir(path):
    """Entries of a state directory, sorted by name. An absent directory
    is empty (nothing recorded yet); one that exists but cannot be listed
    is state that cannot be read, never "nothing there"."""
    try:
        return sorted(Path(path).iterdir())
    except FileNotFoundError:
        return []
    except OSError:
        raise unavailable()


# ----------------------------------------------------------------------
# Fleet
# ----------------------------------------------------------------------

class OperatorView:

    def __init__(self, state_dir, now=None):
        self.state_dir = Path(state_dir)
        self.now = time.time() if now is None else now

    @property
    def registry(self):
        return self.state_dir / "registry"

    def _require_state(self):
        """503 when the Master's state cannot be read at all: a missing or
        unreadable state directory is not "no Agents"."""
        try:
            if not self.state_dir.is_dir():
                raise OSError("state directory missing")
            list(self.state_dir.iterdir())
        except OSError:
            raise unavailable()

    def _agent_records(self):
        self._require_state()

        records = []
        for path in list_dir(self.registry):
            if not valid_agent_id(path.name):
                continue  # temporary files, the lock, anything else
            record = read_record(path, path.name)
            if record is not None:
                records.append((path.name, record))
        return records

    @staticmethod
    def _liveness(record):
        """online, stale, offline, never_seen or unknown.

        Enrollment writes last_seen as the enrollment time; only a
        heartbeat adds last_heartbeat_timestamp. An Agent without it has
        never been seen, which is not the same as offline.
        """
        status = record.get("agent_status")
        if "last_heartbeat_timestamp" not in record:
            return "never_seen"
        return status if status in ("online", "stale", "offline") else "unknown"

    def _latest(self, agent_id):
        """{component: latest snapshot} for one Agent."""
        latest_dir = self.state_dir / "diagnostics" / agent_id / "latest"
        found = {}
        for path in list_dir(latest_dir):
            if path.suffix != ".json":
                continue
            snapshot = read_json(path)
            if isinstance(snapshot, dict) and isinstance(snapshot.get("result"), dict):
                found[path.stem] = snapshot
        return found

    def _problems(self, latest, liveness):
        problems = []
        if liveness == "offline":
            problems.append({"component": "liveness", "severity": "CRITICAL"})
        for component, snapshot in sorted(latest.items()):
            status = snapshot["result"].get("status")
            if status != "OK":
                problems.append({
                    "component": component,
                    "severity": status if status in SEVERITY_RANK else "WARNING",
                })
        return problems

    def _agent_summary(self, agent_id, record):
        liveness = self._liveness(record)
        latest = self._latest(agent_id)
        problems = self._problems(latest, liveness)
        highest = max((p["severity"] for p in problems), key=SEVERITY_RANK.get, default="OK")

        return {
            "agent_id": agent_id,
            "hostname": text(record.get("hostname")),
            "agent_version": text(record.get("agent_version"), 64),
            "liveness": liveness,
            "last_seen": None if liveness == "never_seen" else (
                iso(parse_iso(record.get("last_seen")))),
            "enrolled_at": iso(parse_iso(record.get("created_at"))),
            "highest_severity": highest,
            "problems": problems,
        }

    def agents(self, limit=None, cursor=None):
        limit = page_limit(limit)
        key = lambda item: ((item["hostname"] or "").lower(), item["agent_id"])  # noqa: E731
        summaries = [self._agent_summary(agent_id, record)
                     for agent_id, record in self._agent_records()]
        page, next_cursor = paginate(summaries, key, limit, decode_cursor(cursor, (str, str)))
        return {"api_version": API_VERSION, "agents": page, "next_cursor": next_cursor}

    def agent(self, agent_id, changes=None):
        if not valid_agent_id(agent_id):
            raise invalid("Agent ID must be a UUID.")
        self._require_state()

        record = read_record(self.registry / agent_id, agent_id)
        if record is None:
            raise not_found("Agent")

        limit = page_limit(changes, DEFAULT_CHANGES, MAX_CHANGES, "changes")
        summary = self._agent_summary(agent_id, record)
        components = []

        for component, snapshot in sorted(self._latest(agent_id).items()):
            result = snapshot["result"]
            metrics = result.get("metrics") if isinstance(result.get("metrics"), dict) else {}
            components.append({
                "component": component,
                "status": result.get("status") if result.get("status") in SEVERITY_RANK else "UNKNOWN",
                "observed_at": iso(parse_iso(result.get("timestamp"))),
                "delivery": "delayed" if snapshot.get("delivery") == "delayed" else "live",
                "metrics": {str(k): str(v) for k, v in metrics.items()},
            })

        summary["components"] = components
        summary["recent_changes"] = self._recent_changes(agent_id, limit)
        return {"api_version": API_VERSION, "agent": summary}

    def _recent_changes(self, agent_id, limit):
        """The newest `limit` change records, newest first. Change files
        are one per UTC day and kept 7 days, so this reads at most 7."""
        changes_dir = self.state_dir / "diagnostics" / agent_id / "changes"
        found = []
        for path in reversed(list_dir(changes_dir)):
            if path.suffix != ".jsonl":
                continue
            data = read_bytes(path)
            if data is None:
                continue  # rotated away meanwhile
            for line in reversed(data.decode("utf-8", "replace").splitlines()):
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                change = {
                    "component": text(record.get("component"), 64),
                    "previous_status": text(record.get("previous_status"), 16),
                    "new_status": text(record.get("new_status"), 16),
                    "observed_at": iso(parse_iso(record.get("timestamp"))),
                    "recorded_at": iso(parse_iso(record.get("recorded_at"))),
                    "delivery": "delayed" if record.get("delivery") == "delayed" else "live",
                }
                if isinstance(record.get("new_items"), dict):
                    change["items"] = {str(k): str(v) for k, v in record["new_items"].items()}
                found.append(change)
                if len(found) == limit:
                    return found
        return found

    # ------------------------------------------------------------------
    # Incidents
    # ------------------------------------------------------------------

    @property
    def alerts(self):
        return self.state_dir / "alerts"

    def _silences(self):
        data = read_json(self.alerts / "silences.json")
        found = []
        for silence in (data.get("silences", []) if isinstance(data, dict) else []):
            if isinstance(silence, dict):
                until = parse_iso(silence.get("until"))
                if until and until > self.now:
                    found.append((str(silence.get("agent_id", "")), until))
        return found

    def _hostname(self, agent_id, cache):
        """Display name for an incident. Only a label: a damaged record
        leaves it null here, and the fleet view reports the record."""
        if agent_id not in cache:
            record = read_json(self.registry / agent_id) if valid_agent_id(agent_id) else None
            cache[agent_id] = text(record.get("hostname")) if isinstance(record, dict) else None
        return cache[agent_id]

    def _incident(self, raw, digest, silences, names, source):
        kind = str(raw.get("kind", ""))
        component, _, item = kind.partition("/")
        agent_id = str(raw.get("agent_id", ""))
        silenced = max((until for target, until in silences if target in ("*", agent_id)),
                       default=None)
        active = raw.get("state") == "open"

        return {
            "incident_id": raw.get("id"),
            "revision": digest,
            "agent_id": agent_id,
            "hostname": "Master" if agent_id == "master" else self._hostname(agent_id, names),
            "component": component or None,
            "item": item or None,
            "severity": raw.get("severity") if raw.get("severity") in SEVERITY_RANK else "WARNING",
            "peak_severity": raw.get("peak") if raw.get("peak") in SEVERITY_RANK else None,
            "summary": text(raw.get("text"), 512),
            "condition": "active" if active else "recovered",
            "condition_since": iso(raw.get("opened_at")) if isinstance(raw.get("opened_at"), (int, float)) else None,
            "recovered_at": iso(raw.get("resolved_at")) if not active and isinstance(raw.get("resolved_at"), (int, float)) else None,
            "lifecycle": lifecycle_of(raw),
            # Who acknowledged and when; null for records from before the acknowledge slice
            # or anything that is not a well-formed actor.
            "acknowledged_at": (iso(raw.get("acknowledged_at"))
                                if raw.get("acknowledged") and isinstance(raw.get("acknowledged_at"), (int, float))
                                else None),
            "acknowledged_by": acknowledged_by(raw),
            # Closure; null when not closed or for a malformed record.
            "closed_at": iso(raw.get("closed_at")) if is_closed(raw) else None,
            "closed_by": closed_by(raw),
            "close_reason": close_reason(raw),
            # Notifications for every incident of this server (or all
            # servers): the Agent and wildcard silences of alerts/silences.json.
            "silenced_until": iso(silenced),
            # This occurrence's own silence, while in force (silence action).
            "incident_silence": incident_silence(raw, self.now),
            "notified": bool(raw.get("notified")),
            "reported_late": bool(raw.get("late")),
            "flapping": bool(raw.get("flapping")),
            "source": source,
        }

    def _open_incidents(self):
        """Incidents in alerts/incidents/open: active ones, and recovered
        ones the engine keeps for 30 minutes before history."""
        self._require_state()
        open_dir = self.alerts / "incidents" / "open"
        found = []
        for path in list_dir(open_dir):
            if path.suffix != ".json" or not valid_incident_id(path.stem):
                continue
            data = read_bytes(path)
            if data is None:
                continue  # moved to history meanwhile
            try:
                raw = json.loads(data)
            except ValueError:
                continue
            if isinstance(raw, dict) and raw.get("id") == path.stem:
                found.append((raw, hashlib.sha256(data).hexdigest()[:16]))
        return found

    def _history_incidents(self):
        """Archived incidents (one JSON line each, monthly files, newest
        month first). Bounded by the engine's 3-month retention."""
        history = self.alerts / "incidents" / "history"
        months = [path for path in list_dir(history) if path.suffix == ".jsonl"]
        for path in list(reversed(months))[:HISTORY_MONTHS + 1]:
            data = read_bytes(path)
            if data is None:
                continue  # removed by retention meanwhile
            for line in data.splitlines():
                try:
                    raw = json.loads(line)
                except ValueError:
                    continue
                if isinstance(raw, dict) and valid_incident_id(raw.get("id")):
                    yield raw, hashlib.sha256(line).hexdigest()[:16]

    def incidents(self, condition=None, limit=None, cursor=None):
        """Incidents newest first. condition: active (default), recovered,
        or all; "all" includes the archived history."""
        condition = condition or "active"
        if condition not in ("active", "recovered", "all"):
            raise invalid("condition must be active, recovered or all.")
        limit = page_limit(limit)

        silences, names = self._silences(), {}
        rows = {}
        for raw, digest in self._open_incidents():
            rows[raw["id"]] = self._incident(raw, digest, silences, names, "current")
        if condition == "all":
            for raw, digest in self._history_incidents():
                rows.setdefault(raw["id"], self._incident(raw, digest, silences, names, "history"))

        selected = [row for row in rows.values()
                    if condition == "all" or row["condition"] == condition]
        # Newest first: sort on the negated start time, then the ID.
        key = lambda row: (-(parse_iso(row["condition_since"]) or 0), row["incident_id"])  # noqa: E731
        page, next_cursor = paginate(selected, key, limit, decode_cursor(cursor, (int, str)))
        return {"api_version": API_VERSION, "incidents": page, "next_cursor": next_cursor}

    def incident(self, incident_id):
        if not valid_incident_id(incident_id):
            raise invalid("Incident ID must be 32 lowercase hexadecimal characters.")
        silences, names = self._silences(), {}

        found = None
        for raw, digest in self._open_incidents():
            if raw["id"] == incident_id:
                found = (raw, digest, "current")
                break
        else:
            for raw, digest in self._history_incidents():
                if raw["id"] == incident_id:
                    found = (raw, digest, "history")
                    break
        if found is None:
            raise not_found("Incident")

        raw, digest, source = found
        detail = self._incident(raw, digest, silences, names, source)
        detail["timeline"] = self._timeline(raw)
        return {"api_version": API_VERSION, "incident": detail}

    @staticmethod
    def _timeline(raw):
        """What the alerting state records about this occurrence, oldest
        first. Operator actions (acknowledge, close, silence) join it with
        the write slice."""
        events = []

        def add(at, event):
            if isinstance(at, (int, float)):
                events.append({"at": iso(at), "event": event})

        if raw.get("first_opened_at") not in (None, raw.get("opened_at")):
            add(raw.get("first_opened_at"), "first_started")
        add(raw.get("opened_at"), "condition_started")
        if raw.get("changed_at") not in (raw.get("opened_at"), raw.get("resolved_at")):
            add(raw.get("changed_at"), "severity_changed")
        if raw.get("state") != "open":
            add(raw.get("resolved_at"), "recovered")
        events.sort(key=lambda item: item["at"])
        return events
