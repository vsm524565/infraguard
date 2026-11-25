#!/usr/bin/env python3
"""Compare a Bash probe document with a domain-monitor/watch.py report.

Both are reduced to the same rows, keyed by (check, endpoint, target), and
compared field by field. Differences listed in the contract document as
intended are reported apart from real mismatches.

Live use (queries the real domain once with each program):

    ./domain-monitor/parity.py --live --marker 'Vivek Shyam'
"""

import argparse
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
WEB_FIELDS = ("code", "redirect", "marker_found")
DNS_TYPES = ("A", "AAAA", "CNAME")


def _epoch(value):
    """Timestamps in either program's format -> epoch seconds."""
    if value is None:
        return None
    return int(dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def _query(result):
    return {"status": result["status"], "answers": sorted(result["answers"])}


def rows_from_python(report):
    domain = report["domain"]
    hosts = [domain, f"www.{domain}"]
    rows = {}
    for host in hosts:
        records = report["dns"].get(host, {})
        rows["dns", host, None] = {t: _query(records[t]) for t in DNS_TYPES if t in records}
    rows["mail_dns", domain, None] = {
        name: {t: _query(r) for t, r in records.items()
               if not (name in hosts and t in DNS_TYPES)}
        for name, records in report["dns"].items()
        if name not in hosts or set(records) - set(DNS_TYPES)}
    for host, results in report["web"].items():
        if results.get("status") == "BLOCKED":
            for check in ("tls", "https", "http"):
                rows[check, host, None] = {"outcome": "BLOCKED"}
            continue
        for ip, entry in results.items():
            tls = entry["tls"]
            rows["tls", host, ip] = {"outcome": tls["status"],
                                     "protocol": tls.get("protocol"),
                                     "expires_at": _epoch(tls.get("expires_at")),
                                     "days_remaining": tls.get("days_remaining")}
            for check in ("https", "http"):
                web = entry[check]
                row = {"outcome": web["status"]}
                if web["status"] != "BLOCKED":
                    row.update({k: web.get(k) for k in WEB_FIELDS})
                rows[check, host, ip] = row
    reg = report["registration"]
    rows["registration", domain, None] = {
        "outcome": reg["status"], "registry_status": reg.get("registry_status", []),
        "expires_at": _epoch(reg.get("expires_at")), "days_remaining": reg.get("days_remaining")}
    return rows


def rows_from_bash(doc):
    rows = {}
    for obs in doc["observations"]:
        check, ev = obs["check"], obs["evidence"]
        key = (check, obs["endpoint"], obs["target"])
        if check == "dns":
            rows[key] = {t: _query(ev["records"][t]) for t in DNS_TYPES}
        elif check == "mail_dns":
            rows[key] = {name: {t: _query(r) for t, r in records.items()}
                         for name, records in ev["records"].items()}
        elif check == "registration":
            rows[key] = {"outcome": obs["outcome"], "registry_status": ev["registry_status"],
                         "expires_at": _epoch(ev["expires_at"]),
                         "days_remaining": ev["days_remaining"]}
        elif obs["target"] is None:
            rows[key] = {"outcome": obs["outcome"]}
        elif check == "tls":
            rows[key] = {"outcome": obs["outcome"], "protocol": ev["protocol"],
                         "expires_at": _epoch(ev["expires_at"]),
                         "days_remaining": ev["days_remaining"]}
        elif check in ("https", "http"):
            row = {"outcome": obs["outcome"]}
            if obs["outcome"] != "BLOCKED":
                row.update({k: ev.get(k) for k in WEB_FIELDS})
            rows[key] = row
            rows[key, "stage"] = ev["stage"]
    return rows


def primary_status(doc):
    """The watch.py availability rule, applied to a Bash document."""
    primary = doc["primary_endpoint"]
    https = [o for o in doc["observations"]
             if o["check"] == "https" and o["endpoint"] == primary and o["target"]]
    tls = [o for o in doc["observations"]
           if o["check"] == "tls" and o["endpoint"] == primary and o["target"]]
    outcomes = [o["outcome"] for o in https]
    if not outcomes or all(o != "PASS" for o in outcomes):
        return "DOWN"
    if any(o != "PASS" for o in outcomes) or any(o["outcome"] == "WARNING" for o in tls):
        return "DEGRADED"
    return "UP"


def compare(report, doc):
    """Return (mismatches, accepted) as lists of human-readable strings."""
    expected = rows_from_python(report)
    actual = rows_from_bash(doc)
    stages = {k[0]: v for k, v in actual.items() if len(k) == 2 and k[1] == "stage"}
    actual = {k: v for k, v in actual.items() if not (len(k) == 2 and k[1] == "stage")}
    asked = set(doc["checks"])
    mismatches, accepted = [], []
    for key in sorted(set(expected) | set(actual), key=lambda k: tuple(map(str, k))):
        if key[0] not in asked:
            continue
        want, got = expected.get(key), actual.get(key)
        if want == got:
            continue
        # Intended: a refused or timed-out TCP connection is FAIL/connect in
        # Bash where watch.py reports BLOCKED behind its failed TLS step.
        if (key[0] == "https" and want == {"outcome": "BLOCKED"} and got
                and got["outcome"] == "FAIL" and stages.get(key) == "connect"
                and expected.get(("tls", key[1], key[2]), {}).get("outcome") == "FAIL"):
            accepted.append(f"{key}: watch.py BLOCKED, probe FAIL at connect")
            continue
        mismatches.append(f"{key}: watch.py {want} != probe {got}")
    if "https" in asked:
        mine = primary_status(doc)
        if mine != report["primary_status"]:
            mismatches.append(f"primary: watch.py {report['primary_status']} != probe {mine}")
    return mismatches, accepted


def _run(command):
    result = subprocess.run(command, capture_output=True, text=True, timeout=300, check=False)
    if result.returncode:
        sys.exit(f"{command[0]} exited {result.returncode}: {result.stderr.strip()}")
    return json.loads(result.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--live", action="store_true", help="Run both programs now")
    parser.add_argument("--marker")
    parser.add_argument("--python-report", type=Path, help="Saved watch.py JSON line")
    parser.add_argument("--probe-document", type=Path, help="Saved probe JSON")
    args = parser.parse_args()
    marker = ["--marker", args.marker] if args.marker else []
    if args.live:
        report = _run([sys.executable, str(HERE / "watch.py"), "--once", *marker])
        doc = _run([str(HERE / "domain-probe.sh"), *marker])
    elif args.python_report and args.probe_document:
        report = json.loads(args.python_report.read_text().splitlines()[-1])
        doc = json.loads(args.probe_document.read_text())
    else:
        parser.error("use --live, or both --python-report and --probe-document")
    mismatches, accepted = compare(report, doc)
    print(json.dumps({"python_primary": report["primary_status"],
                      "probe_primary": primary_status(doc),
                      "mismatches": mismatches, "accepted_differences": accepted}, indent=2))
    sys.exit(1 if mismatches else 0)


if __name__ == "__main__":
    main()
