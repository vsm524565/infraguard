"""Edit one saved domain. Design: docs/architecture/domain-edit-backend-plan.md.

    snapshot(config_path, domain)  -> (code, body), code "ok", "domain_missing"
                                      or "config_unreadable"
    update(draft, *, domain, config_path, state_dir, actor, request_id,
           expected_revision, now=None) -> result (as domain_setup_save.save)

Only include_www, the six checks' enabled/schedule and, when the domain is
the only one, the file timezone change. The edit is merged into the saved
entry in place: its index, key order and every other key (marker,
redirect flags, DKIM selectors) stay as saved, as do other entries and
top-level keys (probe_label). A key absent before stays absent.

The draft must be complete (explicit include_www, timezone and six
enabled/schedule pairs) so an omitted field can never silently reset a
saved value. It is checked by domain_setup.preview(), and the whole file
by the dispatcher, exactly as a create; the lock, journal, recovery and
commit are domain_setup_save's, shared with create.

Retries: intent and committed records carry "op": "update". An earlier
terminal record for the request ID is reused only when op, draft digest,
actor and from_revision all match: committed -> duplicate, aborted -> the
update is tried again. Any other earlier use, including a create's, is
request_reused. Request IDs are recognized within the journal's last
domain_setup_save.JOURNAL_TAIL bytes, as for create.

Semantic no-op: the saved entry read with the dispatcher's defaults
(effective_entry, also the snapshot's draft) equal to the edit, with the
zone unchanged, is invalid/no_changes; nothing is written or journaled.
"""

import json
import time
from pathlib import Path

import domain_setup
import domain_setup_save as save_mod

OP = "update"
CHECKS = domain_setup.CHECKS


class Unreadable(ValueError):
    """The saved configuration cannot be edited safely."""


def _no_duplicates(pairs):
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise Unreadable(f"duplicate key {key[:40]!r}")
        seen[key] = value
    return seen


def _no_constant(name):
    raise Unreadable(f"non-finite number {name}")


def load(data):
    """The parsed configuration (None when the file is absent), refusing
    what a rewrite would silently change: duplicate keys, NaN/Infinity, a
    non-integer revision or a non-string timezone."""
    if data is None:
        return None
    try:
        config = json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicates,
                            parse_constant=_no_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise Unreadable(str(error)[:200]) from None
    if not isinstance(config, dict) or not isinstance(config.get("domains"), list):
        raise Unreadable("not a domain configuration")
    if type(config.get("revision", 0)) is not int:
        raise Unreadable("invalid revision")
    if not isinstance(config.get("timezone", "UTC"), str):
        raise Unreadable("invalid timezone")
    return config


def locate(config, name):
    """Index of the one entry named name, None when absent; Unreadable when
    it is listed more than once."""
    found = [i for i, entry in enumerate(config["domains"])
             if isinstance(entry, dict) and entry.get("domain") == name]
    if len(found) > 1:
        raise Unreadable(f"{name} is listed more than once")
    return found[0] if found else None


def effective_entry(entry):
    """{include_www, checks} as the dispatcher reads the saved entry
    (CONFIG_ROWS and load_config defaults), schedules with whitespace
    collapsed as preview normalizes them. Unreadable on a wrong type or
    on an unknown check or check field (the edit would drop it)."""
    include_www = entry.get("include_www", True)
    saved = entry.get("checks", {})
    if not isinstance(include_www, bool) or not isinstance(saved, dict):
        raise Unreadable("invalid include_www or checks")
    # The edit replaces the whole checks object: anything it would not
    # carry over is refused here, never silently dropped.
    if set(saved) - set(CHECKS):
        raise Unreadable("checks has an unknown check")
    checks = {}
    for name in CHECKS:
        value = saved.get(name, {})
        if not isinstance(value, dict):
            raise Unreadable(f"checks.{name} is not an object")
        if set(value) - set(domain_setup.CHECK_KEYS):
            raise Unreadable(f"checks.{name} has an unknown field")
        enabled = value.get("enabled", True)
        schedule = value.get("schedule", domain_setup.DEFAULT_SCHEDULES[name])
        if not isinstance(enabled, bool) or not isinstance(schedule, str):
            raise Unreadable(f"checks.{name} has an invalid value")
        checks[name] = {"enabled": enabled, "schedule": " ".join(schedule.split())}
    return {"include_www": include_www, "checks": checks}


def snapshot(config_path, domain):
    """One coherent read of the saved entry for the edit form."""
    try:
        config = load(save_mod._read_config(Path(config_path)))
        if config is None:
            return "domain_missing", None
        index = locate(config, domain)
        if index is None:
            return "domain_missing", None
        entry = config["domains"][index]
        effective = effective_entry(entry)
    except (OSError, Unreadable):
        return "config_unreadable", None
    zone = config.get("timezone", "UTC")
    selectors = entry.get("dkim_selectors")
    return "ok", {
        "revision": config.get("revision", 0),
        "timezone": zone,
        "other_domains": len(config["domains"]) - 1,
        "draft": {"domain": domain, "include_www": effective["include_www"], "timezone": zone,
                  "checks": effective["checks"], "notifications": {"channel": "none"}},
        # Presence and counts only: the marker text is never returned.
        "preserved": {"marker": "marker" in entry,
                      "require_http_redirect": entry.get("require_http_redirect") is True,
                      "require_www_redirect": entry.get("require_www_redirect") is True,
                      "dkim_selectors": len(selectors) if isinstance(selectors, list) else 0},
    }


# ------------------------------------------------------------------ update

def _complete(draft, errors):
    """Every editable field must be given explicitly."""
    if not isinstance(draft, dict):
        return   # preview reports it
    if "include_www" not in draft:
        errors.add("domain", "include_www: required when editing a saved domain")
    if "timezone" not in draft:
        errors.add("schedules", "timezone: required when editing a saved domain")
    checks = draft.get("checks")
    if not isinstance(checks, dict):
        errors.add("schedules", "checks: all six checks are required when editing a saved domain")
        return
    for name in CHECKS:
        value = checks.get(name)
        if not isinstance(value, dict) or not {"enabled", "schedule"} <= set(value):
            errors.add("schedules", f"checks.{name}: enabled and schedule are required "
                       "when editing a saved domain")


def _digest(domain, preview):
    canonical = json.dumps({"op": OP, "domain": domain, "config": preview["config"],
                            "notifications": preview["notifications"]},
                           separators=(",", ":"), sort_keys=True)
    return save_mod._sha256(canonical.encode("utf-8"))


def update(draft, *, domain, config_path, state_dir, actor, request_id, expected_revision,
           now=None):
    """Edit the saved entry named domain. See the module docstring."""
    actor = save_mod.check_actor(actor)
    config_path, state_dir = Path(config_path), Path(state_dir)
    errors = save_mod._errors()
    save_mod._check_request(request_id, expected_revision, errors)
    _complete(draft, errors)
    preview = domain_setup.preview(draft, now)
    for step, messages in preview["errors"].items():
        for message in messages:
            errors.add(step, message)
    notifications = preview["notifications"]
    if notifications and notifications["channel"] != "none":
        errors.add("notifications", "notifications.channel: Telegram cannot be saved yet; "
                   "choose none (the domain configuration has no notification settings)")
    if errors.any():
        name = preview["config"]["domains"][0]["domain"] if preview["config"] else None
        return save_mod._result("invalid", errors, domain=name)
    edited = preview["config"]["domains"][0]
    if not isinstance(domain, str) or not domain_setup.DOMAIN_RE.fullmatch(domain) \
            or edited["domain"] != domain:
        errors.add("domain", "domain: a saved domain cannot be renamed")
        return save_mod._result("invalid", errors, code="domain_immutable",
                                message="The domain name cannot be changed.",
                                domain=domain if isinstance(domain, str) else None)

    now = time.time() if now is None else now
    return save_mod._transaction(state_dir, config_path, now, domain, lambda journal, records: _locked(
        journal, records, preview, domain, config_path, actor, request_id, expected_revision,
        now, errors))


def _reuse(records, request_id, digest, actor, expected_revision, domain):
    """A result for an earlier use of request_id, or None to go ahead."""
    earlier = save_mod._previous(records, request_id)
    if earlier is None:
        return None
    same = (earlier.get("op") == OP and earlier.get("digest") == digest
            and earlier.get("actor") == actor and earlier.get("from_revision") == expected_revision)
    if same and earlier["event"] == "committed":
        return save_mod._result("duplicate", domain=domain, revision=earlier.get("to_revision"),
                                audit="recorded")
    if same:
        return None   # aborted: the same edit may be tried again
    return save_mod._refuse("conflict", "request_reused",
                            "This request ID was already used for a different save.",
                            domain=domain)


def _locked(journal, records, preview, domain, config_path, actor, request_id,
            expected_revision, now, errors):
    digest = _digest(domain, preview)
    reused = _reuse(records, request_id, digest, actor, expected_revision, domain)
    if reused:
        return reused
    try:
        config = load(save_mod._read_config(config_path))
        index = None if config is None else locate(config, domain)
        saved = None if index is None else config["domains"][index]
        effective = None if saved is None else effective_entry(saved)
    except (OSError, Unreadable) as error:
        save_mod.log_error(f"configuration cannot be edited: {error}")
        return save_mod._refuse("unavailable", "config_unreadable",
                                "The saved domain configuration cannot be read.")
    current = 0 if config is None else config.get("revision", 0)
    if current != expected_revision:
        return save_mod._refuse("conflict", "stale_revision",
                                "The domain configuration changed since this setup was opened. "
                                "Review it again.", domain=domain, current_revision=current)
    if saved is None:
        return save_mod._refuse("conflict", "domain_missing", f"{domain} is not monitored.",
                                domain=domain, current_revision=current)

    zone = preview["config"]["timezone"]
    saved_zone = config.get("timezone", "UTC")
    if zone != saved_zone and len(config["domains"]) > 1:
        errors.add("schedules", f"timezone: saved domains use {saved_zone}; use {saved_zone} "
                   "(one zone applies to every domain, and changing it would reschedule them)")
        return save_mod._result("invalid", errors, domain=domain, current_revision=current)
    edited = {"include_www": preview["config"]["domains"][0]["include_www"],
              "checks": preview["config"]["domains"][0]["checks"]}
    if edited == effective and zone == saved_zone:
        return save_mod._refuse("invalid", "no_changes",
                                "Nothing changed; the saved settings already match.",
                                domain=domain, current_revision=current)
    if current >= save_mod.MAX_REVISION:
        return save_mod._refuse("unavailable", "revision_exhausted",
                                "The configuration revision cannot be increased.")

    # In place: existing keys keep their position; only these two are set.
    entry = dict(saved)
    entry["include_www"] = edited["include_www"]
    entry["checks"] = edited["checks"]
    config["domains"][index] = entry
    if zone != saved_zone:
        config["timezone"] = zone
    config["revision"] = current + 1
    body = (json.dumps(config, indent=2, ensure_ascii=True) + "\n").encode("utf-8")
    if len(body) > save_mod.MAX_CONFIG_BYTES:
        errors.add("review", f"The configuration would exceed {save_mod.MAX_CONFIG_BYTES} bytes.")
        return save_mod._result("invalid", errors, domain=domain, current_revision=current)
    return save_mod._commit(journal, config_path, body, config["revision"], actor, request_id,
                            digest, domain, expected_revision, now, errors, op=OP)
