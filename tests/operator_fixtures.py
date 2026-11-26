"""Synthetic Master state for the operator view, API and CLI tests.

No real host names, chat IDs or credentials: three made-up Agents with a
mix of liveness, results, changes and incidents, plus files the
projections must ignore.
"""

import calendar
import json
import time
from pathlib import Path

NOW = calendar.timegm((2026, 11, 25, 12, 0, 0))

ONLINE = "11111111-1111-4111-8111-111111111111"    # web-01, disk CRITICAL
OFFLINE = "22222222-2222-4222-8222-222222222222"   # db-01, offline
NEVER = "33333333-3333-4333-8333-333333333333"     # new-01, enrolled, never seen
INCIDENT_DISK = "a" * 32       # active, web-01 disk
INCIDENT_CRON = "b" * 32       # recovered, web-01 services/cron
INCIDENT_OFFLINE = "c" * 32    # active, db-01 liveness
INCIDENT_OLD = "d" * 32        # archived history


def iso(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")


def build(root):
    """Write the fixture state under `root`; return the state directory."""
    state = Path(root) / "state"
    registry = state / "registry"

    write_json(registry / ONLINE, {
        "agent_id": ONLINE, "hostname": "web-01", "agent_version": "0.3.13",
        "public_key": "-----BEGIN PUBLIC KEY-----\nSECRETLOOKINGKEY\n-----END PUBLIC KEY-----\n",
        "enrollment_status": "enrolled", "agent_status": "online",
        "created_at": iso(NOW - 86400 * 10), "last_seen": iso(NOW - 20),
        "last_heartbeat_timestamp": iso(NOW - 21),
    })
    write_json(registry / OFFLINE, {
        "agent_id": OFFLINE, "hostname": "db-01", "agent_version": "0.3.12",
        "public_key": "x", "agent_status": "offline",
        "created_at": iso(NOW - 86400 * 9), "last_seen": iso(NOW - 900),
        "last_heartbeat_timestamp": iso(NOW - 901),
    })
    # Enrolled but never sent a heartbeat: last_seen is the enrollment time.
    write_json(registry / NEVER, {
        "agent_id": NEVER, "public_key": "x", "agent_status": "unknown",
        "created_at": iso(NOW - 3600), "last_seen": iso(NOW - 3600),
    })
    (registry / f"{ONLINE}.tmp").write_text("{half written")
    (registry / "notes.txt").write_text("not an Agent")

    latest = state / "diagnostics" / ONLINE / "latest"
    for component, status, metrics in (
            ("cpu", "OK", {"usage_percent": "4"}),
            ("disk", "CRITICAL", {"usage_percent": "93"}),
            ("services", "OK", {"service_cron": "RUNNING", "failed_services": "0"})):
        write_json(latest / f"{component}.json", {
            "agent_id": ONLINE, "message_id": f"m-{component}", "received_at": iso(NOW - 60),
            "result": {"component": component, "timestamp": iso(NOW - 60),
                       "status": status, "metrics": metrics}})
    write_json(state / "diagnostics" / OFFLINE / "latest" / "memory.json", {
        "result": {"component": "memory", "timestamp": iso(NOW - 960), "status": "WARNING",
                   "metrics": {"usage_percent": "77"}}, "delivery": "delayed"})

    changes = state / "diagnostics" / ONLINE / "changes"
    changes.mkdir(parents=True)
    day1 = [{"agent_id": ONLINE, "component": "services", "previous_status": "OK",
             "new_status": "CRITICAL", "timestamp": iso(NOW - 86400 - 600),
             "recorded_at": iso(NOW - 86400 - 599), "metrics": {},
             "previous_items": {"cron": "RUNNING"}, "new_items": {"cron": "STOPPED"}}]
    day2 = [{"agent_id": ONLINE, "component": "services", "previous_status": "CRITICAL",
             "new_status": "OK", "timestamp": iso(NOW - 3000), "recorded_at": iso(NOW - 2999),
             "metrics": {}, "previous_items": {"cron": "STOPPED"}, "new_items": {"cron": "RUNNING"},
             "delivery": "delayed"},
            {"agent_id": ONLINE, "component": "disk", "previous_status": "OK",
             "new_status": "CRITICAL", "timestamp": iso(NOW - 600), "recorded_at": iso(NOW - 599),
             "metrics": {"usage_percent": "93"}}]
    (changes / "2026-11-24.jsonl").write_text("".join(json.dumps(r) + "\n" for r in day1))
    (changes / "2026-11-25.jsonl").write_text("".join(json.dumps(r) + "\n" for r in day2) + "not json\n")

    open_dir = state / "alerts" / "incidents" / "open"
    base = {"notified": True, "late": False, "flapping": False, "acknowledged": False,
            "reopen_times": [], "seq": 1}
    write_json(open_dir / f"{INCIDENT_DISK}.json", dict(base, **{
        "id": INCIDENT_DISK, "key": f"{ONLINE}/disk", "agent_id": ONLINE, "kind": "disk",
        "state": "open", "severity": "CRITICAL", "peak": "CRITICAL", "text": "disk / at 93%",
        "opened_at": NOW - 600, "changed_at": NOW - 600}))
    write_json(open_dir / f"{INCIDENT_CRON}.json", dict(base, **{
        "id": INCIDENT_CRON, "key": f"{ONLINE}/services/cron", "agent_id": ONLINE,
        "kind": "services/cron", "state": "resolved", "severity": "CRITICAL",
        "text": "service cron stopped", "opened_at": NOW - 3600, "changed_at": NOW - 3000,
        "resolved_at": NOW - 3000, "late": True, "acknowledged": True}))
    write_json(open_dir / f"{INCIDENT_OFFLINE}.json", dict(base, **{
        "id": INCIDENT_OFFLINE, "key": f"{OFFLINE}/liveness", "agent_id": OFFLINE,
        "kind": "liveness", "state": "open", "severity": "CRITICAL", "text": "no heartbeat",
        "opened_at": NOW - 901, "changed_at": NOW - 901}))
    (open_dir / "notes.json").write_text("{}")

    history = state / "alerts" / "incidents" / "history"
    history.mkdir(parents=True)
    (history / "2026-10.jsonl").write_text(json.dumps(dict(base, **{
        "id": INCIDENT_OLD, "key": f"{ONLINE}/cpu", "agent_id": ONLINE, "kind": "cpu",
        "state": "resolved", "severity": "WARNING", "text": "cpu at 85%",
        "opened_at": NOW - 86400 * 40, "changed_at": NOW - 86400 * 40,
        "resolved_at": NOW - 86400 * 40 + 1200})) + "\n")

    write_json(state / "alerts" / "silences.json", {"silences": [
        {"agent_id": OFFLINE, "until": iso(NOW + 3600)},
        {"agent_id": ONLINE, "until": iso(NOW - 60)},      # expired
    ]})
    return state
