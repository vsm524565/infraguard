"""Read-only projection of alerts/channel-status.json (runtime B2).
Design: docs/architecture/domain-notifications-backend-plan.md, "Runtime B2".

One module for every reader, so the rules are the same everywhere:

    operator API  read_status() + project()     the file, as served
    gateway       check_answer()                an operator answer, rebuilt
    panel         recheck() + domain_runtime()  one domain's runtime

The output is rebuilt from allowlisted keys only: no source field is
copied through, so a token, a full chat ID, a chat-ID hash or Telegram's
text can never pass. Anything malformed or contradictory is "invalid".
Operational claims are null unless the evidence is fresh; they are never
replaced by inactive or healthy defaults. This module needs no access to
alerts/ except read_status(), which only the operator API calls.
"""

import errno
import json
import math
import os
import re
import stat

import domain_setup

API_VERSION = "1"
SCHEMA = "infraguard.alert-channel-status"
MAX_STATUS_BYTES = 256 * 1024
MAX_AGE = 120            # seconds: older is stale
MAX_AHEAD = 5            # seconds: further ahead is future
MAX_ROUTES = 1000
MAX_DOMAINS = 10000      # adopted and domains, each
MAX_COUNT = 10 ** 9
MAX_TIME = 10 ** 11      # seconds since 1970 (year 5138): any time beyond is invalid
MAX_REVISION = 999999999   # domain_setup_save.MAX_REVISION

EVIDENCE = ("fresh", "stale", "missing", "unreadable", "invalid", "future")
CLAIMS = ("run_interval_seconds", "alerting_enabled", "channels", "global", "routes",
          "preferences", "domains")
SOURCE_DELIVERY = {"ok": "no_recent_failure", "failing": "failing",
                   "config_error": "config_error", "disabled": "disabled"}
DELIVERY = tuple(SOURCE_DELIVERY.values())
# alert_engine.FAILURE_TEXT's codes (a test keeps them equal).
REASONS = ("unreachable", "rate_limited", "server_error", "chat_migrated", "bad_request",
           "unauthorized", "forbidden", "not_found", "refused")
HOLDS = ("alerting_disabled", "silenced", "preferences_unreadable")
STATES = ("absent", "ok", "unreadable")
DESTINATIONS = ("chat", "global", "none", "unconfigured")
MASKED_RE = re.compile(r"\*\*\*(?:[0-9]{4})?")
# alert_config.SUPPORTED_CHANNELS (a test keeps them equal): an explicit
# list, so no other text (a chat ID, a token) can pass as a channel name.
CHANNELS = ("telegram",)


class Invalid(ValueError):
    pass


# ---------------------------------------------------------------- reading

def _no_duplicates(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise Invalid("duplicate key")
        data[key] = value
    return data


def _no_constant(name):
    raise Invalid(f"{name} is not a number")


def _finite(text):
    value = float(text)
    if not math.isfinite(value):
        raise Invalid("number out of range")
    return value


def parse(raw):
    """JSON from bytes: strict UTF-8, no duplicate keys, no NaN/Infinity."""
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates,
                          parse_constant=_no_constant, parse_float=_finite)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Invalid("not valid JSON") from None


def read_status(path):
    """("missing" | "unreadable" | "invalid", None) or ("ok", data).
    A symbolic link, a directory or other non-regular file is unreadable;
    the read never goes past MAX_STATUS_BYTES + 1 bytes."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError as error:
        return ("missing" if error.errno == errno.ENOENT else "unreadable"), None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return "unreadable", None
        if info.st_size > MAX_STATUS_BYTES:
            return "invalid", None
        chunks, total = [], 0
        while total <= MAX_STATUS_BYTES:
            chunk = os.read(fd, MAX_STATUS_BYTES + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    except OSError:
        return "unreadable", None
    finally:
        os.close(fd)
    if total > MAX_STATUS_BYTES:
        return "invalid", None
    try:
        return "ok", parse(b"".join(chunks))
    except Invalid:
        return "invalid", None


# ------------------------------------------------------------- validation

def _require(condition, what):
    if not condition:
        raise Invalid(what)


def _object(value, keys, what):
    _require(isinstance(value, dict) and all(key in value for key in keys), what)
    return value


def _number(value, what, null=False):
    """A time: an int or finite float from 0 to MAX_TIME. The range is
    checked before any float conversion, so an integer too large for a
    float (10**400) is refused instead of raising OverflowError."""
    if value is None and null:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Invalid(what)
    _require(0 <= value <= MAX_TIME, what)     # int/float comparison never overflows
    _require(isinstance(value, int) or math.isfinite(value), what)
    return value


def _count(value, what, null=False):
    if value is None and null:
        return None
    _require(type(value) is int and 0 <= value <= MAX_COUNT, what)
    return value


def _masked(value, null=False):
    if value is None and null:
        return None
    _require(isinstance(value, str) and MASKED_RE.fullmatch(value) is not None, "masked")
    return value


def _domain(value):
    _require(isinstance(value, str) and domain_setup.DOMAIN_RE.fullmatch(value) is not None,
             "domain")
    return value


def _delivery_row(value, deliveries, telegram):
    """{delivery, reason, failing_since, dropped_at} rebuilt and checked."""
    row = _object(value, ("delivery", "reason", "failing_since", "dropped_at"), "delivery row")
    delivery = deliveries.get(row["delivery"]) if isinstance(row["delivery"], str) else None
    _require(delivery is not None, "delivery")
    reason = row["reason"]
    _require(reason is None or reason in REASONS, "reason")
    _require((reason is not None) == (delivery == "config_error"), "reason without config_error")
    failing_since = _number(row["failing_since"], "failing_since", null=True)
    dropped_at = _number(row["dropped_at"], "dropped_at", null=True)
    _require((delivery == "disabled") == (not telegram), "disabled delivery")
    if delivery == "no_recent_failure":
        _require(failing_since is None and dropped_at is None, "failure without failing")
    if delivery == "failing":
        _require(failing_since is not None or dropped_at is not None, "failing without time")
    return {"delivery": delivery, "reason": reason, "failing_since": failing_since,
            "dropped_at": dropped_at}


def claims(data, source):
    """The rebuilt claims of a status file (source=True: delivery "ok") or
    of a fresh projection (source=False: "no_recent_failure")."""
    deliveries = SOURCE_DELIVERY if source else {name: name for name in DELIVERY}
    interval = data["run_interval_seconds"]
    _require(type(interval) is int and 1 <= interval <= 3600, "run_interval_seconds")
    channels = data["channels"]
    _require(isinstance(channels, list) and len(channels) <= len(CHANNELS)
             and all(isinstance(c, str) and c in CHANNELS for c in channels)
             and len(set(channels)) == len(channels), "channels")
    enabled = data["alerting_enabled"]
    _require(isinstance(enabled, bool) and enabled == bool(channels), "alerting_enabled")
    telegram = "telegram" in channels

    source_global = _object(data["global"], ("destination_configured", "masked", "queued"),
                            "global")
    _require(isinstance(source_global["destination_configured"], bool), "destination_configured")
    glob = {"destination_configured": source_global["destination_configured"],
            "masked": _masked(source_global["masked"], null=True),
            **_delivery_row(source_global, deliveries, telegram),
            "queued": _count(source_global["queued"], "queued")}

    _require(isinstance(data["routes"], list) and len(data["routes"]) <= MAX_ROUTES, "routes")
    routes = [{"masked": _masked(_object(row, ("masked", "queued"), "route")["masked"]),
               **_delivery_row(row, deliveries, telegram),
               "queued": _count(row["queued"], "queued")} for row in data["routes"]]

    prefs = _object(data["preferences"], ("state", "hold", "held_notes", "adopted", "suppressed",
                                          "legacy", "unattributed_queued"), "preferences")
    _require(prefs["state"] in STATES, "state")
    hold = prefs["hold"]
    _require(hold is None or hold in HOLDS, "hold")
    _require((hold == "alerting_disabled") == (not enabled), "alerting_disabled hold")
    _require(prefs["state"] != "unreadable" or hold is not None, "unreadable without a hold")
    adopted = prefs["adopted"]
    _require(isinstance(adopted, dict) and len(adopted) <= MAX_DOMAINS, "adopted")
    adopted = {_domain(name): revision for name, revision in adopted.items()}
    _require(all(type(r) is int and 1 <= r <= MAX_REVISION for r in adopted.values()),
             "revision")
    domains = _domains(data["domains"], deliveries, telegram)
    if hold is not None:
        _require(not adopted and not domains and prefs["unattributed_queued"] is None,
                 "held status with adoption")
        unattributed = None
    else:
        _require(prefs["held_notes"] == 0, "held notes without a hold")
        unattributed = _count(prefs["unattributed_queued"], "unattributed_queued")
        listed = {name for name, row in domains.items() if row["destination"] != "unconfigured"}
        _require(listed == set(adopted), "adopted and domains differ")
    preferences = {"state": prefs["state"], "hold": hold,
                   "held_notes": _count(prefs["held_notes"], "held_notes"), "adopted": adopted,
                   "suppressed": _count(prefs["suppressed"], "suppressed"),
                   "legacy": _count(prefs["legacy"], "legacy"),
                   "unattributed_queued": unattributed}
    return {"run_interval_seconds": interval, "alerting_enabled": enabled,
            "channels": list(channels), "global": glob, "routes": routes,
            "preferences": preferences, "domains": domains}


def _domains(value, deliveries, telegram):
    _require(isinstance(value, dict) and len(value) <= MAX_DOMAINS, "domains")
    rows = {}
    for name, row in value.items():
        row = _object(row, ("destination", "current", "earlier_queued"), "domain row")
        _require(row["destination"] in DESTINATIONS, "destination")
        current = row["current"]
        _require((current is not None) == (row["destination"] == "chat"), "current route")
        if current is not None:
            current = {**_delivery_row(current, deliveries, telegram),
                       "queued": _count(_object(current, ("queued",), "current")["queued"],
                                        "queued")}
        rows[_domain(name)] = {"destination": row["destination"], "current": current,
                               "earlier_queued": _count(row["earlier_queued"], "earlier_queued")}
    return rows


# ------------------------------------------------------------- projection

def freshness(generated_at, now):
    """(evidence, age_seconds); inclusive at both bounds."""
    age = now - generated_at
    if age > MAX_AGE:
        return "stale", math.floor(age)
    if age < -MAX_AHEAD:
        return "future", None
    return "fresh", max(0, math.floor(age))


def _empty(evidence, generated_at=None, age=None):
    return {"evidence": evidence, "generated_at": generated_at, "age_seconds": age,
            "max_age_seconds": MAX_AGE, **{claim: None for claim in CLAIMS}}


def project(result, now):
    """The "alerting" object for read_status()'s result at `now`."""
    kind, data = result
    if kind != "ok":
        return _empty(kind)
    try:
        _object(data, ("schema", "schema_version", "generated_at", *CLAIMS), "status")
        _require(data["schema"] == SCHEMA and type(data["schema_version"]) is int
                 and data["schema_version"] == 1, "schema")
        generated_at = _number(data["generated_at"], "generated_at")
        built = claims(data, source=True)
    except (ValueError, TypeError, OverflowError, RecursionError):   # Invalid is a ValueError
        return _empty("invalid")
    evidence, age = freshness(generated_at, now)
    if evidence != "fresh":
        return _empty(evidence, generated_at, age)
    return {**_empty("fresh", generated_at, age), **built}


def operator_body(state_dir, now):
    """GET /api/v1/operator/alerting/status."""
    path = os.path.join(state_dir, "alerts", "channel-status.json")
    return {"api_version": API_VERSION, "alerting": project(read_status(path), now)}


def check_alerting(value):
    """A projection's "alerting" object, rebuilt; Invalid when it breaks
    any rule (the operator API and the gateway must agree exactly). Any
    other exception from a malformed value is raised as Invalid too."""
    try:
        return _check_alerting(value)
    except Invalid:
        raise
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise Invalid("alerting") from None


def _check_alerting(value):
    alerting = _object(value, ("evidence", "generated_at", "age_seconds", "max_age_seconds",
                               *CLAIMS), "alerting")
    evidence = alerting["evidence"]
    _require(evidence in EVIDENCE, "evidence")
    _require(type(alerting["max_age_seconds"]) is int
             and alerting["max_age_seconds"] == MAX_AGE, "max_age_seconds")
    if evidence in ("missing", "unreadable", "invalid"):
        _require(alerting["generated_at"] is None and alerting["age_seconds"] is None,
                 "time without evidence")
        generated_at = age = None
    else:
        generated_at = _number(alerting["generated_at"], "generated_at")
        age = _count(alerting["age_seconds"], "age_seconds", null=evidence == "future")
        _require((age is None) == (evidence == "future"), "age_seconds")
    if evidence != "fresh":
        _require(all(alerting[claim] is None for claim in CLAIMS), "claims without evidence")
        return _empty(evidence, generated_at, age)
    return {**_empty("fresh", generated_at, age), **claims(alerting, source=False)}


def check_answer(body):
    """An operator API 200 answer for the alerting route, rebuilt."""
    _require(isinstance(body, dict) and body.get("api_version") == API_VERSION
             and "alerting" in body and "error" not in body, "answer")
    return {"api_version": API_VERSION, "alerting": check_alerting(body["alerting"])}


def unavailable(evidence="unavailable"):
    """The panel's own evidence when it has no valid projection."""
    return _empty(evidence)


def recheck(alerting, now):
    """Freshness again at the reader's clock: fresh can only become stale
    or future here, and a non-fresh answer is never raised."""
    if alerting["evidence"] != "fresh":
        return alerting
    evidence, age = freshness(alerting["generated_at"], now)
    if evidence != "fresh":
        return _empty(evidence, alerting["generated_at"], age)
    return {**alerting, "age_seconds": age}


# ----------------------------------------------------------- panel runtime

def domain_runtime(domain, entry, alerting):
    """The panel's runtime object for one domain. `entry` is its saved
    store entry (None: no saved preferences, revision 0); `alerting` a
    checked, rechecked projection. Tables: the plan, "Runtime B2"."""
    runtime = {"integrated": True, "evidence": alerting["evidence"],
               "generated_at": alerting["generated_at"], "age_seconds": alerting["age_seconds"],
               "alerting_enabled": None, "adoption": "unknown", "hold": None,
               "adopted_revision": None, "delivery": "unknown", "reason": None,
               "failing_since": None, "dropped_at": None, "queued": None, "earlier_queued": None}
    if alerting["evidence"] != "fresh":
        return runtime                                               # D1
    runtime["alerting_enabled"] = alerting["alerting_enabled"]
    preferences = alerting["preferences"]
    if preferences["hold"] is not None:
        runtime.update(adoption="held", hold=preferences["hold"])    # A1-A3, D2
        return runtime
    row = alerting["domains"].get(domain)
    runtime["earlier_queued"] = row["earlier_queued"] if row else 0
    adopted = preferences["adopted"].get(domain)
    if adopted is None:
        return runtime                                               # A7, D3
    saved = entry["revision"] if entry else 0
    runtime["adopted_revision"] = adopted
    if adopted < saved:
        runtime["adoption"] = "pending"                              # A5
        return runtime
    expected = None
    if entry is not None:
        expected = "none" if entry["mode"] == "none" else entry["destination"]["kind"]
    if adopted > saved or row is None or row["destination"] != expected:
        runtime["adoption"] = "mismatch"                             # A6, A8
        return runtime
    runtime["adoption"] = "current"                                  # A4
    if expected == "none":
        runtime["delivery"] = "not_applicable"                       # D4
        return runtime
    source = alerting["global"] if expected == "global" else row["current"]   # D5, D6
    runtime.update({key: source[key] for key in ("delivery", "reason", "failing_since",
                                                 "dropped_at", "queued")})
    return runtime
