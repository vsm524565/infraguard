#!/usr/bin/env python3
"""infraguard-operator: the Master's operator view on the command line.

    infraguard-operator agents [--limit N] [--cursor C] [--json]
    infraguard-operator agent AGENT_ID [--changes N] [--json]
    infraguard-operator incidents [--condition active|recovered|all]
                                  [--limit N] [--cursor C] [--json]
    infraguard-operator incident INCIDENT_ID [--json]
    infraguard-operator domains [--limit N] [--cursor C] [--json]
    infraguard-operator domain DOMAIN [--json]
    infraguard-operator acknowledge INCIDENT_ID --revision REVISION [--json]
    infraguard-operator close INCIDENT_ID --revision REVISION --reason TEXT [--json]
    infraguard-operator silence INCIDENT_ID --revision REVISION --minutes N
                                --reason TEXT [--json]

acknowledge, close and silence need the revision shown by `incident
INCIDENT_ID`: they are refused (stale_revision, incident_closed) if the
incident changed since, and are never retried automatically. Read the
incident again and decide. silence stops this occurrence's notifications
for N minutes (5 to 1440) from now; a new silence replaces it. Close and
silence reasons are kept in the incident record and the operator audit
log: never put credentials in them.

Talks to the operator API over its Master-local socket
(INFRAGUARD_OPERATOR_SOCKET, default /run/infraguard-operator/operator.sock),
so it shows exactly what the API, and later the web UI, show. --json
prints the API's answer unchanged.

Exit status: 0 success, 1 the API answered with an error, 2 usage,
3 the operator API could not be reached.
"""

import argparse
import http.client
import json
import os
import socket
import sys
from urllib.parse import quote, urlencode

from onboarding_os import OS_FAMILIES, os_family

DEFAULT_SOCKET = "/run/infraguard-operator/operator.sock"
PREFIX = "/api/v1/operator"
TIMEOUT = 15


class UnixHTTPConnection(http.client.HTTPConnection):

    def __init__(self, path):
        super().__init__("localhost", timeout=TIMEOUT)
        self.socket_path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(TIMEOUT)
        sock.connect(self.socket_path)
        self.sock = sock


def request(socket_path, target, body=None):
    """(status, parsed JSON body) from the operator API: GET, or POST of
    `body` (a dict, sent as JSON) when given."""
    connection = UnixHTTPConnection(socket_path)
    try:
        if body is None:
            connection.request("GET", target)
        else:
            # UTF-8 as is (not \u escapes), so a reason of 160 characters
            # always fits the API's body limit.
            connection.request("POST", target,
                               body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                               headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def target_for(args):
    def with_query(path, **params):
        params = {k: v for k, v in params.items() if v is not None}
        return path + ("?" + urlencode(params) if params else "")

    if args.command == "onboarding-create":
        return f"{PREFIX}/onboarding/sessions"
    if args.command in ("onboarding", "onboarding-cancel"):
        suffix = "/cancel" if args.command == "onboarding-cancel" else ""
        return f"{PREFIX}/onboarding/sessions/{quote(args.id, safe='')}{suffix}"
    if args.command == "agents":
        return with_query(f"{PREFIX}/agents", limit=args.limit, cursor=args.cursor)
    if args.command == "agent":
        return with_query(f"{PREFIX}/agents/{quote(args.id, safe='')}", changes=args.changes)
    if args.command == "incidents":
        return with_query(f"{PREFIX}/incidents", condition=args.condition,
                          limit=args.limit, cursor=args.cursor)
    if args.command == "domains":
        return with_query(f"{PREFIX}/domains", limit=args.limit, cursor=args.cursor)
    if args.command == "domain":
        return f"{PREFIX}/domains/{quote(args.id, safe='')}"
    if args.command in ("acknowledge", "close", "silence"):
        return f"{PREFIX}/incidents/{quote(args.id, safe='')}/{args.command}"
    return f"{PREFIX}/incidents/{quote(args.id, safe='')}"


def body_for(args):
    """The JSON body of a write command, or None for a read."""
    if args.command == "onboarding-create":
        return {"os": args.os, "time_sync": args.time_sync, "replace": args.replace}
    if args.command == "onboarding-cancel":
        return {}
    if args.command == "acknowledge":
        return {"revision": args.revision}
    if args.command == "close":
        return {"revision": args.revision, "reason": args.reason}
    if args.command == "silence":
        return {"revision": args.revision, "reason": args.reason, "minutes": args.minutes}
    return None


# ----------------------------------------------------------------------
# Readable output
# ----------------------------------------------------------------------

def cell(value):
    return "-" if value is None else str(value)


def table(rows, headers):
    widths = [max(len(h), *(len(cell(row[i])) for row in rows)) if rows else len(h)
              for i, h in enumerate(headers)]
    lines = ["  ".join(h.ljust(w) for h, w in zip(headers, widths))]
    lines += ["  ".join(cell(v).ljust(w) for v, w in zip(row, widths)) for row in rows]
    return "\n".join(line.rstrip() for line in lines)


def show_agents(body):
    agents = body["agents"]
    if not agents:
        return "No Agents enrolled."
    rows = [(a["hostname"], a["liveness"], a["agent_version"], a["last_seen"],
             a["highest_severity"],
             ", ".join(f"{p['component']} {p['severity']}" for p in a["problems"]) or None)
            for a in agents]
    out = table(rows, ["HOST", "LIVENESS", "VERSION", "LAST SEEN (UTC)", "WORST", "PROBLEMS"])
    return out + next_page(body)


def show_agent(body):
    a = body["agent"]
    lines = [
        f"Agent      {a['hostname'] or '-'}  ({a['agent_id']})",
        f"Liveness   {a['liveness']}, last seen {cell(a['last_seen'])}",
        f"Version    {cell(a['agent_version'])}, enrolled {cell(a['enrolled_at'])}",
        f"Worst      {a['highest_severity']}",
        "",
        table([(c["component"], c["status"], c["observed_at"], c["delivery"])
               for c in a["components"]], ["COMPONENT", "STATUS", "OBSERVED (UTC)", "DELIVERY"])
        if a["components"] else "No diagnostic results yet.",
        "",
        "Recent changes:",
        table([(c["observed_at"], c["component"], f"{cell(c['previous_status'])} -> {cell(c['new_status'])}",
                c["delivery"]) for c in a["recent_changes"]],
              ["OBSERVED (UTC)", "COMPONENT", "CHANGE", "DELIVERY"])
        if a["recent_changes"] else "  none",
    ]
    return "\n".join(lines)


def silenced_cell(i):
    """Server-wide silence and this incident's own, whichever is set."""
    cells = []
    if i.get("silenced_until"):
        cells.append(f"until {i['silenced_until']}")
    if i.get("incident_silence"):
        cells.append(f"incident until {i['incident_silence']['until']}")
    return ", ".join(cells) or None


def show_incidents(body):
    incidents = body["incidents"]
    if not incidents:
        return "No incidents."
    rows = [(i["severity"], i["hostname"], what_of(i),
             i["condition"], i["lifecycle"], i["condition_since"],
             silenced_cell(i), i["incident_id"])
            for i in incidents]
    out = table(rows, ["SEVERITY", "HOST", "WHAT", "CONDITION", "LIFECYCLE",
                       "SINCE (UTC)", "SILENCED", "ID"])
    return out + next_page(body)


def show_incident(body):
    i = body["incident"]
    what = what_of(i)
    lines = [
        f"Incident   {i['incident_id']}  (revision {i['revision']}, {i['source']})",
        f"Server     {cell(i['hostname'])}  ({i['agent_id']})",
        f"Problem    {i['severity']} {what}: {cell(i['summary'])}",
        f"Condition  {i['condition']} since {cell(i['condition_since'])}"
        + (f", recovered {i['recovered_at']}" if i["recovered_at"] else ""),
        f"Lifecycle  {i['lifecycle']}"
        + (f" by {acknowledger(i.get('closed_by'))} at {i['closed_at']}: {cell(i.get('close_reason'))}"
           if i.get("closed_at") else "")
        + (f"{', acknowledged' if i.get('closed_at') else ''}"
           f" by {acknowledger(i.get('acknowledged_by'))} at {i['acknowledged_at']}"
           if i.get("acknowledged_at") else "")
        + (f", silenced until {i['silenced_until']}" if i["silenced_until"] else ""),
        *([f"Silenced   until {s['until']} ({s['minutes']} min) by {acknowledger(s.get('muted_by'))}"
           f" at {s['muted_at']}: {cell(s.get('reason'))}"] if (s := i.get("incident_silence")) else []),
        f"Notified   {'yes' if i['notified'] else 'no'}"
        + (", reported late" if i["reported_late"] else "")
        + (", flapping" if i["flapping"] else ""),
        "",
        "Timeline:",
    ]
    lines += [f"  {event['at']}  {event['event']}" for event in i.get("timeline", [])] or ["  none"]
    return "\n".join(lines)


def issue_text(issue):
    """One endpoint issue: "tls www.example.com FAIL"."""
    return f"{issue['check']} {issue['endpoint']} {issue['outcome']}"


def show_domains(body):
    domains = body["domains"]
    if not domains:
        return "No domains monitored."
    rows = []
    for d in domains:
        primary = d["primary"] or {}
        last = d["last_observation"] or {}
        rows.append((d["domain"], primary.get("status"),
                     ", ".join(issue_text(i) for i in d["endpoint_issues"]) or None,
                     last.get("slot") and f"{last['slot']} ({cell(last.get('probe_label'))})",
                     d["freshness"],
                     ", ".join(f"{i['check']} {i['severity']}" for i in d["open_incidents"]) or None))
    out = table(rows, ["DOMAIN", "PRIMARY", "ENDPOINT ISSUES", "LAST OBSERVATION (UTC)",
                       "FRESHNESS", "OPEN INCIDENTS"])
    return out + next_page(body)


def show_domain(body):
    d = body["domain"]
    primary = d["primary"] or {}
    last = d["last_observation"] or {}
    expiry = d["expiry"]

    def expires(entry):
        if entry is None:
            return "-"
        if entry.get("days_remaining") is None:
            return f"{entry['outcome']}, expiry not known, checked {cell(entry.get('checked_at'))}"
        return (f"{entry['outcome']}, {entry['days_remaining']} days "
                f"(until {entry['expires_at']}), checked {cell(entry.get('checked_at'))}")

    lines = [
        f"Domain        {d['domain']}  (primary {d['primary_endpoint']})",
        f"Primary       {cell(primary.get('status'))}: {cell(primary.get('reason'))}",
        f"              slot {cell(primary.get('slot'))}, last success {cell(primary.get('last_success_slot'))}, "
        f"{cell(primary.get('consecutive_failed'))} failed in a row",
        f"Freshness     {d['freshness']}, last observation {cell(last.get('slot'))} "
        f"from probe {cell(last.get('probe_label'))}",
        f"Certificate   {expires(expiry['certificate'])}",
        f"Registration  {expires(expiry['registration'])}",
        "",
        "Endpoint issues:",
    ]
    lines += [f"  {issue_text(i)}: {cell(i['reason'])}" for i in d["endpoint_issues"]] or ["  none"]
    lines += ["", table(
        [(c["check"], c["slot"], c["freshness"], c["next_due"],
          ", ".join(f"{o['endpoint']} {o['outcome']}" for o in c["observations"]))
         for c in d["checks"]],
        ["CHECK", "SLOT (UTC)", "FRESHNESS", "NEXT DUE (UTC)", "RESULTS"])
        if d["checks"] else "No observations yet."]
    incidents = d["incidents"]["open"] + d["incidents"]["recent"]
    lines += ["", "Incidents:"]
    lines += [f"  {i['condition']:<9}  {i['severity']:<8}  {i['check']:<12}  since {i['since_slot']}"
              + (f", recovered {i['recovered_slot']}" if i["recovered_slot"] else "")
              + f"  {cell(i['summary'])}  ({i['incident_id']})"
              for i in incidents] or ["  none"]
    return "\n".join(lines)


def what_of(incident):
    """component or component/item, tolerating a missing component."""
    what = incident.get("component") or "-"
    return what + (f"/{incident['item']}" if incident.get("item") else "")


def next_page(body):
    cursor = body.get("next_cursor")
    return f"\n\nMore: add --cursor {cursor}" if cursor else ""


def acknowledger(actor):
    actor = actor or {}
    return actor.get("user") or (f"uid {actor['uid']}" if "uid" in actor else "unknown")


def show_acknowledge(body):
    who = acknowledger(body.get("acknowledged_by"))
    if body.get("changed"):
        lines = [f"Acknowledged {body['incident_id']} as {who} at {cell(body.get('acknowledged_at'))}"
                 f" (revision {body['revision']})."]
        if body.get("audit") != "recorded":
            lines.append("Warning: the audit record could not be written (the acknowledgement stands).")
        if body.get("commit") != "durable":
            lines.append("Warning: the change may not survive a crash (directory sync failed).")
        return "\n".join(lines)
    return (f"Already acknowledged by {who} at {cell(body.get('acknowledged_at'))}"
            f" (revision {body['revision']}); nothing changed.")


def show_close(body):
    who = acknowledger(body.get("closed_by"))
    if body.get("changed"):
        lines = [f"Closed {body['incident_id']} ({body.get('condition')}) as {who} at "
                 f"{cell(body.get('closed_at'))} (revision {body['revision']})."]
        if body.get("condition") == "active":
            lines.append("The problem is still active on the server; it stays listed as active.")
        if body.get("audit") != "recorded":
            lines.append("Warning: the audit record could not be written (the closure stands).")
        if body.get("commit") != "durable":
            lines.append("Warning: the change may not survive a crash (directory sync failed).")
        return "\n".join(lines)
    return (f"Already closed by {who} at {cell(body.get('closed_at'))} with this reason"
            f" (revision {body['revision']}); nothing changed.")


def show_silence(body):
    s = body.get("incident_silence") or {}
    who = acknowledger(s.get("muted_by"))
    if body.get("changed"):
        lines = [f"Silenced {body['incident_id']} until {cell(s.get('until'))} ({cell(s.get('minutes'))} min)"
                 f" as {who} (revision {body['revision']}). It stays listed as active."]
        if body.get("audit") != "recorded":
            lines.append("Warning: the audit record could not be written (the silence stands).")
        if body.get("commit") != "durable":
            lines.append("Warning: the change may not survive a crash (directory sync failed).")
        return "\n".join(lines)
    return (f"Already silenced by {who} until {cell(s.get('until'))} with this reason and duration"
            f" (revision {body['revision']}); nothing changed.")


SHOW = {"agents": show_agents, "agent": show_agent,
        "incidents": show_incidents, "incident": show_incident,
        "domains": show_domains, "domain": show_domain,
        "acknowledge": show_acknowledge, "close": show_close, "silence": show_silence,
        "onboarding-create": lambda body: json.dumps(body, indent=2, sort_keys=True),
        "onboarding": lambda body: json.dumps(body, indent=2, sort_keys=True),
        "onboarding-cancel": lambda body: json.dumps(body, indent=2, sort_keys=True)}


def parser():
    p = argparse.ArgumentParser(prog="infraguard-operator",
                                description="InfraGuard operator view.")
    p.add_argument("--socket", default=os.environ.get("INFRAGUARD_OPERATOR_SOCKET", DEFAULT_SOCKET),
                   help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="command", required=True)

    agents = sub.add_parser("agents", help="every Agent with liveness, version and problems")
    agents.add_argument("--limit")
    agents.add_argument("--cursor")
    agent = sub.add_parser("agent", help="one Agent: components and recent changes")
    agent.add_argument("id")
    agent.add_argument("--changes")
    incidents = sub.add_parser("incidents", help="incidents, newest first")
    incidents.add_argument("--condition", choices=["active", "recovered", "all"])
    incidents.add_argument("--limit")
    incidents.add_argument("--cursor")
    incident = sub.add_parser("incident", help="one incident with its timeline")
    incident.add_argument("id")
    domains = sub.add_parser("domains", help="monitored domains with availability and issues")
    domains.add_argument("--limit")
    domains.add_argument("--cursor")
    domain = sub.add_parser("domain", help="one domain: checks, expiry and incidents")
    domain.add_argument("id", metavar="DOMAIN")
    acknowledge = sub.add_parser("acknowledge",
                                 help="acknowledge an active incident (needs its current revision)")
    acknowledge.add_argument("id", metavar="INCIDENT_ID")
    acknowledge.add_argument("--revision", required=True,
                             help="the revision shown by `incident INCIDENT_ID`")
    close = sub.add_parser("close", help="close an incident with a reason (needs its current revision)")
    close.add_argument("id", metavar="INCIDENT_ID")
    close.add_argument("--revision", required=True, help="the revision shown by `incident INCIDENT_ID`")
    close.add_argument("--reason", required=True,
                       help="why (1-160 printable characters; kept in the record and audit log, no credentials)")

    silence = sub.add_parser("silence", help="stop this incident's notifications for a while "
                                             "(needs its current revision)")
    silence.add_argument("id", metavar="INCIDENT_ID")
    silence.add_argument("--revision", required=True, help="the revision shown by `incident INCIDENT_ID`")
    silence.add_argument("--minutes", required=True, type=int, help="how long, from now: 5 to 1440")
    silence.add_argument("--reason", required=True,
                         help="why (1-160 printable characters; kept in the record and audit log, no credentials)")

    onboarding_create = sub.add_parser("onboarding-create", help="create an enrollment session")
    onboarding_create.add_argument("--os", required=True, choices=OS_FAMILIES, type=os_family)
    onboarding_create.add_argument("--time-sync", required=True, choices=["chrony", "existing"])
    onboarding_create.add_argument("--replace", action="store_true")
    onboarding = sub.add_parser("onboarding", help="show an enrollment session")
    onboarding.add_argument("id")
    onboarding_cancel = sub.add_parser("onboarding-cancel", help="cancel an issued enrollment session")
    onboarding_cancel.add_argument("id")
    for each in (agents, agent, incidents, incident, domains, domain, acknowledge, close, silence,
                 onboarding_create, onboarding, onboarding_cancel):
        each.add_argument("--json", action="store_true", help="print the API's JSON answer")
    return p


def main(argv):
    try:
        args = parser().parse_args(argv[1:])
    except SystemExit as exit_:
        return 2 if exit_.code else 0

    try:
        status, body = request(args.socket, target_for(args), body_for(args))
    except (OSError, http.client.HTTPException, ValueError) as failure:
        print(f"ERROR: cannot reach the operator API at {args.socket}: {failure}", file=sys.stderr)
        return 3

    if args.json:
        print(json.dumps(body, indent=2, sort_keys=True))
    elif status in (200, 201):
        print(SHOW[args.command](body))

    if status not in (200, 201):
        message = body.get("error", {}).get("message", f"HTTP {status}") if isinstance(body, dict) else f"HTTP {status}"
        if status == 409 and isinstance(body, dict) and body.get("revision"):
            message += f" (current revision {body['revision']})"
        if not args.json:
            print(f"ERROR: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
