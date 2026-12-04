"""Per-domain routing of domain notifications (runtime B1).
Design: docs/architecture/domain-notifications-backend-plan.md, "Runtime B1".

The alert engine (alert_engine.py) reads the panel's saved preferences once
per run (read_preferences) and routes each queued domain note:

    no entry, legacy note without "domain", or destination global
        -> the global queue outbox/telegram, exactly as before
    mode none        -> not sent; the note is removed in the run's commit
    destination chat -> outbox/telegram-routes, data.route = {kind, chat_id},
                        data.domain = the note's domain (B2 attribution)

An unreadable store holds every domain note (none is read or removed).
A route is bound when its entry is committed: a later preference change
never re-routes an entry already in the outbox. telegram-routes keeps
order per destination; one destination failing or backing off never
blocks another, or the global queue. Older engines never read it, so a
downgrade leaves routed entries waiting instead of sending them to the
global chat.

Full chat IDs stay in the restricted alerts/ files (outbox, commit record,
state). Log lines and alerts/channel-status.json carry only masked IDs,
never a chat-ID hash. A notification dropped after 24 hours leaves
dropped_at in its destination's state for 24 hours (B2), so a drop never
reads as delivered.
"""

import hashlib
import json
import time

import alert_telegram
import domain_notifications as store
import domain_setup

ROUTES_CHANNEL = "telegram-routes"
STATUS_FILE = "channel-status.json"
STATUS_SCHEMA = "infraguard.alert-channel-status"
RUN_INTERVAL = 30            # the infraguard-alerts timer
DROP_RETENTION = 86400       # a drop is reported this long (alert_engine.MAX_NOTIFICATION_AGE)
mask = store.mask


class Preferences:
    """One read of the store: state "absent", "ok" or "unreadable"."""

    def __init__(self, state, domains):
        self.state, self.domains = state, domains


class Report:
    """What this run did with domain notes, for the status file."""

    def __init__(self, preferences=None):
        self.state = preferences.state if preferences else "absent"
        domains = preferences.domains if preferences else {}
        self.revisions = {name: entry["revision"] for name, entry in domains.items()}
        # (kind, chat_id) per store entry; full IDs stay in memory only.
        self.destinations = {name: route(name, preferences) for name in domains}
        self.hold, self.held, self.suppressed, self.legacy = None, 0, 0, 0


def read_preferences(master_state_dir):
    """Preferences; "unreadable" for anything but a readable store or an
    absent one (a permission error is unreadable, never absent)."""
    try:
        data = store._read_store(store.resolve_store_dir(master_state_dir))
        loaded = store.load(data)
    except (OSError, ValueError):   # store.Unreadable is a ValueError
        return Preferences("unreadable", {})
    return Preferences("absent" if data is None else "ok", loaded["domains"])


def note_domain(item):
    """(valid, domain). A note without the field is legacy: (True, None)."""
    if "domain" not in item:
        return True, None
    domain = item["domain"]
    return isinstance(domain, str) and domain_setup.DOMAIN_RE.fullmatch(domain) is not None, domain


def route(domain, preferences):
    """("global", None), ("none", None) or ("chat", chat_id). Never guessed:
    a legacy note (domain None) or a domain without an entry is global."""
    entry = preferences.domains.get(domain) if domain else None
    if entry is None:
        return "global", None
    if entry["mode"] == "none":
        return "none", None
    destination = entry["destination"]
    return ("chat", destination["chat_id"]) if destination["kind"] == "chat" else ("global", None)


def valid_domain(value):
    return isinstance(value, str) and domain_setup.DOMAIN_RE.fullmatch(value) is not None


def valid_route(value):
    return (isinstance(value, dict) and set(value) == {"kind", "chat_id"}
            and value["kind"] == "chat" and isinstance(value["chat_id"], str)
            and store.CHAT_ID_RE.fullmatch(value["chat_id"]) is not None)


def route_key(chat_id):
    return hashlib.sha256(chat_id.encode("utf-8")).hexdigest()[:16]


def routed_entries(routed, directory, prefix, now):
    """Outbox entries for (notification_id, label, text, chat_id, domain)
    routed in this run; one already queued (same ID) is not queued again."""
    files = []
    for position, (notification_id, label, text, chat_id, domain) in enumerate(routed):
        if any(directory.glob(f"*-{notification_id}.json")):
            continue
        files.append({"channel": ROUTES_CHANNEL,
                      "name": f"{int(now * 1000):015d}-{position:04d}-{notification_id}.json",
                      "data": {"id": notification_id, "label": label, "text": prefix + text,
                               "created": now, "attempts": 0, "next_attempt": now,
                               "route": {"kind": "chat", "chat_id": chat_id},
                               "domain": domain}})
    return files


# -------------------------------------------------------------- delivery

def deliver(delivery):
    """Send outbox/telegram-routes for an alert_engine.AlertDelivery, oldest
    first per destination, within the same time budget."""
    import alert_engine as engine   # at call time: alert_engine imports this module

    routes = delivery.state.setdefault("routes", {})
    blocked = set()
    for path in sorted((delivery.root / "outbox" / ROUTES_CHANNEL).glob("*.json")):
        if time.monotonic() - delivery.started > engine.SEND_BUDGET:
            return
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            item = None
        if not (isinstance(item, dict) and valid_route(item.get("route"))
                and ("domain" not in item or valid_domain(item["domain"]))
                and isinstance(item.get("text"), str) and engine.is_number(item.get("created"))
                and engine.is_number(item.get("next_attempt")) and engine.is_count(item.get("attempts"))):
            engine.log("ERROR", f"{ROUTES_CHANNEL}: unreadable notification {path.name} removed.")
            path.unlink(missing_ok=True)
            continue
        chat_id = item["route"]["chat_id"]
        key, masked = route_key(chat_id), mask(chat_id)
        if key in blocked:
            continue
        if delivery.now - item["created"] > engine.MAX_NOTIFICATION_AGE:
            engine.log("ERROR", f"{ROUTES_CHANNEL}: dropped {item.get('label')} for {masked} "
                                "after 24 h of failed delivery.")
            if not isinstance(routes.get(key), dict):
                routes[key] = {"masked": masked}
            record_drop(delivery, routes[key])
            path.unlink(missing_ok=True)
            continue
        if item["next_attempt"] > delivery.now:
            blocked.add(key)   # keep this destination's order; others go on
            continue
        try:
            alert_telegram.send_message(delivery.settings.telegram_token, chat_id, item["text"],
                                        timeout=engine.SEND_TIMEOUT)
        except alert_telegram.TelegramError as error:
            _failed(engine, delivery, path, item, key, masked, error)
            blocked.add(key)
            continue
        path.unlink(missing_ok=True)
        engine.log("INFO", f"{ROUTES_CHANNEL}: sent {item.get('label')} to {masked}")
        state = routes.get(key)
        if isinstance(state, dict):
            state.pop("config_error", None)
            if state.pop("failing_since", None) is not None:
                engine.log("INFO", f"{ROUTES_CHANNEL}: delivery to {masked} restored.")
            if state.get("dropped_at") is None:   # a recent drop stays reported
                del routes[key]


def record_drop(delivery, state):
    """Note a drop in a destination's state (a channel's or a route's) and
    save state.json before the caller removes the entry, so a restart
    cannot forget it. Kept DROP_RETENTION seconds (write_status)."""
    import alert_engine as engine

    state["dropped_at"] = delivery.now
    engine.atomic_write_json(delivery.root / "state.json", delivery.state)


def _failed(engine, delivery, path, item, key, masked, error):
    item["attempts"] += 1
    if error.retryable:
        delay = error.retry_after or engine.RETRY_DELAYS[
            min(item["attempts"], len(engine.RETRY_DELAYS)) - 1]
    else:
        delay = engine.CONFIG_ERROR_RETRY
    item["next_attempt"] = delivery.now + delay
    engine.atomic_write_json(path, item)

    state = delivery.state["routes"].setdefault(key, {"masked": masked})
    code, text = engine.failure(error)   # a code: Telegram's text is never kept or logged
    if not error.retryable:
        if state.get("config_error") != code:
            state["config_error"] = code
            hint = (f" Save its new chat ID ({mask(error.migrate_to)}) for this domain."
                    if error.migrate_to else "")
            engine.log("ERROR", f"{ROUTES_CHANNEL}: {masked}: {text}.{hint} Retrying hourly.")
    elif "failing_since" not in state:
        engine.log("WARN", f"{ROUTES_CHANNEL}: delivery to {masked} failing: {text}. "
                           "Retrying; next log when it recovers.")
    state.setdefault("failing_since", delivery.now)


# ---------------------------------------------------------------- status

def _delivery(enabled, state):
    if not enabled:
        return "disabled"
    if state.get("config_error"):
        return "config_error"
    return ("failing" if state.get("failing_since") is not None
            or state.get("dropped_at") is not None else "ok")


def _row(enabled, state):
    state = state if isinstance(state, dict) else {}
    delivery = _delivery(enabled, state)
    return {"delivery": delivery,
            "reason": state.get("config_error") if delivery == "config_error" else None,
            "failing_since": state.get("failing_since"), "dropped_at": state.get("dropped_at")}


def _expire_drop(state, now):
    """Forget a drop older than DROP_RETENTION (or not a time)."""
    if not isinstance(state, dict) or "dropped_at" not in state:
        return
    dropped = state["dropped_at"]
    if (isinstance(dropped, bool) or not isinstance(dropped, (int, float))
            or not now - dropped <= DROP_RETENTION):
        del state["dropped_at"]


def _scan(directory, destinations):
    """Routed entries in outbox/telegram-routes:
    routes      {route key: (masked, count)}
    current     {domain: count bound to its adopted chat}
    earlier     {domain: count bound to any other chat}
    unattributed  entries without "domain" (an earlier version's)
    An entry with an invalid domain is counted under its route only; the
    next delivery removes it."""
    routes, current, earlier, unattributed = {}, {}, {}, 0
    for path in directory.glob("*.json"):
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not (isinstance(item, dict) and valid_route(item.get("route"))):
            continue
        chat_id = item["route"]["chat_id"]
        key = route_key(chat_id)
        masked, count = routes.get(key, (mask(chat_id), 0))
        routes[key] = (masked, count + 1)
        if "domain" not in item:
            unattributed += 1
        elif valid_domain(item["domain"]):
            domain = item["domain"]
            bucket = current if destinations.get(domain) == ("chat", chat_id) else earlier
            bucket[domain] = bucket.get(domain, 0) + 1
    return routes, current, earlier, unattributed


def _domains(enabled, report, route_states, current, earlier):
    rows = {}
    for domain, (kind, chat_id) in report.destinations.items():
        row = {"destination": kind, "current": None, "earlier_queued": earlier.get(domain, 0)}
        if kind == "chat":
            row["current"] = {**_row(enabled, route_states.get(route_key(chat_id))),
                              "queued": current.get(domain, 0)}
        rows[domain] = row
    for domain, count in earlier.items():
        rows.setdefault(domain, {"destination": "unconfigured", "current": None,
                                 "earlier_queued": count})
    return rows


def write_status(root, settings, state, report, now):
    """alerts/channel-status.json (0600, atomic): runtime status without a
    token, a full chat ID, a chat-ID hash or Telegram's error text. Route
    state for a destination with nothing queued is forgotten here, except
    a drop, kept DROP_RETENTION seconds."""
    import alert_engine as engine

    held = report.hold is not None
    routes, current, earlier, unattributed = _scan(
        root / "outbox" / ROUTES_CHANNEL, {} if held else report.destinations)
    queued = sum(1 for _ in (root / "outbox" / "telegram").glob("*.json"))
    route_states = state.setdefault("routes", {})
    for key in list(route_states):
        entry = route_states[key]
        _expire_drop(entry, now)
        if key in routes:
            continue
        if isinstance(entry, dict) and "dropped_at" in entry:
            route_states[key] = {"masked": entry.get("masked"), "dropped_at": entry["dropped_at"]}
        else:
            del route_states[key]
    enabled = "telegram" in settings.channels
    channels = state.get("channels")
    channel = channels.get("telegram") if isinstance(channels, dict) else None
    _expire_drop(channel, now)
    rows = dict(routes)
    for key, entry in route_states.items():   # a recent drop with nothing queued
        if key not in rows and isinstance(entry, dict):
            rows[key] = (entry.get("masked"), 0)
    status = {
        "schema": STATUS_SCHEMA, "schema_version": 1, "generated_at": now,
        "run_interval_seconds": RUN_INTERVAL,
        "alerting_enabled": bool(settings.channels), "channels": list(settings.channels),
        "global": {"destination_configured": enabled and bool(settings.telegram_chat_id),
                   "masked": mask(settings.telegram_chat_id) if enabled and settings.telegram_chat_id
                   else None,
                   **_row(enabled, channel), "queued": queued},
        "routes": sorted(({"masked": masked, "queued": count,
                           **_row(enabled, route_states.get(key, {}))}
                          for key, (masked, count) in rows.items()),
                         key=lambda row: (row["masked"] or "", -row["queued"])),
        "preferences": {"state": report.state, "hold": report.hold, "held_notes": report.held,
                        "adopted": {} if held else report.revisions,
                        "suppressed": report.suppressed, "legacy": report.legacy,
                        "unattributed_queued": None if held else unattributed},
        "domains": {} if held else _domains(enabled, report, route_states, current, earlier),
    }
    engine.atomic_write_json(root / STATUS_FILE, status)
