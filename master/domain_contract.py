"""Validate InfraGuard domain observation documents, schema version 1.

The Bash probe (domain-monitor/domain-probe.sh) produces these documents and
the Master bridge (master/domain_bridge.py) accepts them. The rules are written out in
docs/architecture/domain-observation-contract.md. Standard library only.

    from domain_contract import validate
    problems = validate(document)   # [] when the document is valid
"""

import datetime as dt
import ipaddress
import re

SCHEMA = "infraguard.domain-observations"
SCHEMA_VERSION = 1
CHECKS = ("dns", "https", "tls", "http", "mail_dns", "registration")
OUTCOMES = ("PASS", "WARNING", "FAIL", "BLOCKED", "OBSERVED", "UNKNOWN")
PER_ADDRESS = ("https", "tls", "http")
STAGES = ("connect", "tls", "http")

MAX_OBSERVATIONS = 64
MAX_STRING = 4096
MAX_DOCUMENT_BYTES = 256 * 1024

DOMAIN_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.com")
LABEL_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
SLOT_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:00Z")

ENVELOPE_KEYS = {"schema", "schema_version", "producer", "probe_label", "config_revision",
                 "next_slots", "domain",
                 "primary_endpoint", "endpoints", "slot", "started_at",
                 "finished_at", "checks", "observations"}
OBSERVATION_KEYS = {"check", "endpoint", "target", "outcome", "reason",
                    "observed_at", "evidence"}


def _time(value):
    if not isinstance(value, str) or not TIME_RE.fullmatch(value):
        return None
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


def _strings_bounded(value, path, problems):
    """Every string anywhere in the value is at most MAX_STRING long."""
    if isinstance(value, str):
        if len(value) > MAX_STRING:
            problems.append(f"{path}: string longer than {MAX_STRING}")
    elif isinstance(value, dict):
        for key, item in value.items():
            _strings_bounded(item, f"{path}.{key}", problems)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _strings_bounded(item, f"{path}[{index}]", problems)


def _web_evidence(evidence, path, problems):
    for key in ("url", "stage", "code", "redirect", "expected_code",
                "expected_redirect", "marker_found", "timing_ms"):
        if key not in evidence:
            problems.append(f"{path}: missing {key}")
    if evidence.get("stage") not in STAGES:
        problems.append(f"{path}.stage: not one of {STAGES}")
    for key in ("code", "expected_code"):
        value = evidence.get(key)
        if value is not None and (type(value) is not int or not 100 <= value <= 599):
            problems.append(f"{path}.{key}: not an HTTP status or null")
    if evidence.get("marker_found") not in (True, False, None):
        problems.append(f"{path}.marker_found: not true, false or null")
    timing = evidence.get("timing_ms")
    if not isinstance(timing, dict) or any(
            type(v) not in (int, float) or v < 0 for v in timing.values()):
        problems.append(f"{path}.timing_ms: not an object of non-negative numbers")


def _observation(obs, index, doc, problems):
    path = f"observations[{index}]"
    if not isinstance(obs, dict):
        problems.append(f"{path}: not an object")
        return
    keys = set(obs)
    if keys != OBSERVATION_KEYS:
        problems.append(f"{path}: keys {sorted(keys ^ OBSERVATION_KEYS)} missing or unexpected")
        return
    check, outcome, target = obs["check"], obs["outcome"], obs["target"]
    if check not in CHECKS:
        problems.append(f"{path}.check: unknown {check!r}")
        return
    if check not in doc.get("checks", []):
        problems.append(f"{path}.check: {check} was not requested")
    if outcome not in OUTCOMES:
        problems.append(f"{path}.outcome: unknown {outcome!r}")
    if not isinstance(obs["reason"], str) or not obs["reason"]:
        problems.append(f"{path}.reason: empty")
    if _time(obs["observed_at"]) is None:
        problems.append(f"{path}.observed_at: not a UTC time")
    if not isinstance(obs["evidence"], dict):
        problems.append(f"{path}.evidence: not an object")
        return

    endpoints = doc.get("endpoints", [])
    if check in ("mail_dns", "registration"):
        if obs["endpoint"] != doc.get("domain"):
            problems.append(f"{path}.endpoint: must be the domain")
    elif obs["endpoint"] not in endpoints:
        problems.append(f"{path}.endpoint: not in endpoints")

    if target is None:
        if check in PER_ADDRESS and outcome != "BLOCKED":
            problems.append(f"{path}.target: null is only allowed for BLOCKED {check}")
    else:
        if check not in PER_ADDRESS:
            problems.append(f"{path}.target: {check} has no target")
        try:
            ipaddress.ip_address(target)
        except (ValueError, TypeError):
            problems.append(f"{path}.target: not an IP address")

    evidence = obs["evidence"]
    if check in ("https", "http") and target is not None:
        _web_evidence(evidence, f"{path}.evidence", problems)
    elif check == "tls" and target is not None:
        for key in ("protocol", "expires_at", "days_remaining"):
            if key not in evidence:
                problems.append(f"{path}.evidence: missing {key}")
        if outcome in ("PASS", "WARNING") and _time(evidence.get("expires_at")) is None:
            problems.append(f"{path}.evidence.expires_at: not a UTC time")
    elif check == "dns":
        records = evidence.get("records")
        if not isinstance(records, dict) or set(records) != {"A", "AAAA", "CNAME"}:
            problems.append(f"{path}.evidence.records: needs A, AAAA and CNAME")
    elif check == "registration":
        for key in ("source", "registry_status", "expires_at", "days_remaining"):
            if key not in evidence:
                problems.append(f"{path}.evidence: missing {key}")


def validate(doc):
    """Return a list of problems; an empty list means the document is valid."""
    problems = []
    if not isinstance(doc, dict):
        return ["document: not an object"]
    if doc.get("schema") != SCHEMA:
        return [f"schema: expected {SCHEMA!r}"]
    if doc.get("schema_version") != SCHEMA_VERSION:
        return [f"schema_version: unsupported {doc.get('schema_version')!r}"]
    keys = set(doc)
    if keys != ENVELOPE_KEYS:
        return [f"document: keys {sorted(keys ^ ENVELOPE_KEYS)} missing or unexpected"]

    producer = doc["producer"]
    if (not isinstance(producer, dict) or producer.get("name") != "infraguard-domain-probe"
            or not isinstance(producer.get("version"), str)):
        problems.append("producer: needs name infraguard-domain-probe and a version")
    if not isinstance(doc["probe_label"], str) or not LABEL_RE.fullmatch(doc["probe_label"]):
        problems.append("probe_label: invalid")
    revision = doc["config_revision"]
    if revision is not None and (type(revision) is not int or not 1 <= revision <= 999999999):
        problems.append("config_revision: not null or a whole number from 1 to 999999999")
    domain = doc["domain"]
    if not isinstance(domain, str) or not DOMAIN_RE.fullmatch(domain):
        problems.append("domain: not a lowercase .com name")
    if doc["primary_endpoint"] != domain:
        problems.append("primary_endpoint: must equal domain in version 1")
    if doc["endpoints"] not in ([domain], [domain, f"www.{domain}"]):
        problems.append("endpoints: must be [domain] or [domain, www.domain]")
    if not isinstance(doc["slot"], str) or not SLOT_RE.fullmatch(doc["slot"]) \
            or _time(doc["slot"]) is None:
        problems.append("slot: not a whole UTC minute")
    started, finished = _time(doc["started_at"]), _time(doc["finished_at"])
    if started is None or finished is None:
        problems.append("started_at/finished_at: not UTC times")
    elif finished < started:
        problems.append("finished_at: before started_at")
    checks = doc["checks"]
    if (not isinstance(checks, list) or not checks
            or checks != [c for c in CHECKS if c in checks] or len(set(checks)) != len(checks)):
        problems.append("checks: must be a non-empty list in canonical order")

    next_slots = doc["next_slots"]
    slot = _time(doc["slot"])
    if next_slots is not None:
        if not isinstance(next_slots, dict):
            problems.append("next_slots: not an object or null")
        else:
            for check, times in next_slots.items():
                if check not in (checks if isinstance(checks, list) else []):
                    problems.append(f"next_slots.{check}: check was not requested")
                    continue
                parsed = [_time(t) for t in times] if isinstance(times, list) else [None]
                if (not 1 <= len(parsed) <= 3 or None in parsed
                        or any(not SLOT_RE.fullmatch(t) for t in times)
                        or parsed != sorted(set(parsed))
                        or (slot is not None and parsed[0] <= slot)):
                    problems.append(f"next_slots.{check}: 1-3 whole minutes after slot, oldest first")

    observations = doc["observations"]
    if not isinstance(observations, list):
        return problems + ["observations: not a list"]
    if len(observations) > MAX_OBSERVATIONS:
        problems.append(f"observations: more than {MAX_OBSERVATIONS}")
    seen = set()
    for index, obs in enumerate(observations):
        _observation(obs, index, doc, problems)
        if isinstance(obs, dict):
            key = (obs.get("check"), obs.get("endpoint"), obs.get("target"))
            if key in seen:
                problems.append(f"observations[{index}]: duplicate {key}")
            seen.add(key)
    _strings_bounded(doc, "document", problems)
    return problems


if __name__ == "__main__":
    import json
    import sys

    raw = sys.stdin.buffer.read(MAX_DOCUMENT_BYTES + 1)
    if len(raw) > MAX_DOCUMENT_BYTES:
        sys.exit(f"document larger than {MAX_DOCUMENT_BYTES} bytes")
    found = validate(json.loads(raw))
    for problem in found:
        print(problem, file=sys.stderr)
    sys.exit(1 if found else 0)
