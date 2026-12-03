"""Per-domain routing of domain notifications (runtime B1).
Design: docs/architecture/domain-notifications-backend-plan.md, "Runtime B1".

The alert engine (alert_engine.py) reads the panel's saved preferences once
per run (read_preferences) and routes each queued domain note:

    no entry, legacy note without "domain", or destination global
        -> the global queue outbox/telegram, exactly as before
    mode none        -> not sent; the note is removed in the run's commit
    destination chat -> outbox/telegram-routes, data.route = {kind, chat_id}

An unreadable store holds every domain note (none is read or removed).
A route is bound when its entry is committed: a later preference change
never re-routes an entry already in the outbox. telegram-routes keeps
order per destination; one destination failing or backing off never
blocks another, or the global queue. Older engines never read it, so a
downgrade leaves routed entries waiting instead of sending them to the
global chat.

Full chat IDs stay in the restricted alerts/ files (outbox, commit record,
state). Log lines and alerts/channel-status.json carry only masked IDs.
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
mask = store.mask


class Preferences:
    """One read of the store: state "absent", "ok" or "unreadable"."""

    def __init__(self, state, domains):
        self.state, self.domains = state, domains


class Report:
    """What this run did with domain notes, for the status file."""

    def __init__(self, preferences=None):
        self.state = preferences.state if preferences else "absent"
        self.revisions = ({name: entry["revision"] for name, entry in preferences.domains.items()}
                          if preferences else {})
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


def valid_route(value):
    return (isinstance(value, dict) and set(value) == {"kind", "chat_id"}
            and value["kind"] == "chat" and isinstance(value["chat_id"], str)
            and store.CHAT_ID_RE.fullmatch(value["chat_id"]) is not None)


def route_key(chat_id):
    return hashlib.sha256(chat_id.encode("utf-8")).hexdigest()[:16]


def routed_entries(routed, directory, prefix, now):
    """Outbox entries for (notification_id, label, text, chat_id) routed in
    this run; one already queued (same ID) is not queued again."""
    files = []
    for position, (notification_id, label, text, chat_id) in enumerate(routed):
        if any(directory.glob(f"*-{notification_id}.json")):
            continue
        files.append({"channel": ROUTES_CHANNEL,
                      "name": f"{int(now * 1000):015d}-{position:04d}-{notification_id}.json",
                      "data": {"id": notification_id, "label": label, "text": prefix + text,
                               "created": now, "attempts": 0, "next_attempt": now,
                               "route": {"kind": "chat", "chat_id": chat_id}}})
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
        if routes.pop(key, None) is not None:
            engine.log("INFO", f"{ROUTES_CHANNEL}: delivery to {masked} restored.")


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
    return "failing" if state.get("failing_since") is not None else "ok"


def _queued(directory):
    """{route key: (masked, count)} of a routes outbox; a plain count of
    any other outbox."""
    routes, plain = {}, 0
    for path in directory.glob("*.json"):
        plain += 1
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(item, dict) and valid_route(item.get("route")):
            chat_id = item["route"]["chat_id"]
            masked, count = routes.get(route_key(chat_id), (mask(chat_id), 0))
            routes[route_key(chat_id)] = (masked, count + 1)
    return routes, plain


def write_status(root, settings, state, report, now):
    """alerts/channel-status.json (0600, atomic): runtime status without a
    token, a full chat ID or Telegram's error text. Route failure state for
    a destination with nothing queued is forgotten here."""
    import alert_engine as engine

    routes, _ = _queued(root / "outbox" / ROUTES_CHANNEL)
    _, queued = _queued(root / "outbox" / "telegram")
    route_states = state.setdefault("routes", {})
    for key in [key for key in route_states if key not in routes]:
        del route_states[key]
    enabled = "telegram" in settings.channels
    channel = state.get("channels", {}).get("telegram", {})
    status = {
        "schema": STATUS_SCHEMA, "schema_version": 1, "generated_at": now,
        "run_interval_seconds": RUN_INTERVAL,
        "alerting_enabled": bool(settings.channels), "channels": list(settings.channels),
        "global": {"destination_configured": enabled and bool(settings.telegram_chat_id),
                   "masked": mask(settings.telegram_chat_id) if enabled and settings.telegram_chat_id
                   else None,
                   "delivery": _delivery(enabled, channel), "reason": channel.get("config_error"),
                   "failing_since": channel.get("failing_since"), "queued": queued},
        "routes": sorted(({"masked": masked, "queued": count,
                           "delivery": _delivery(enabled, route_states.get(key, {})),
                           "reason": route_states.get(key, {}).get("config_error"),
                           "failing_since": route_states.get(key, {}).get("failing_since")}
                          for key, (masked, count) in routes.items()),
                         key=lambda row: (row["masked"], -row["queued"])),
        "preferences": {"state": report.state, "hold": report.hold, "held_notes": report.held,
                        "adopted": report.revisions if report.hold is None else {},
                        "suppressed": report.suppressed, "legacy": report.legacy},
    }
    engine.atomic_write_json(root / STATUS_FILE, status)
