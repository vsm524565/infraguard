"""Synthetic observation documents for the Master domain tests.

Each document passes master/domain_contract.py, so the tests exercise the
same shapes the probe produces (tests/test_domain_probe.py checks the
probe itself against local fixtures).
"""

import calendar
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "master"))

import domain_contract  # noqa: E402

DOMAIN = "vivekshyamm.com"
WWW = f"www.{DOMAIN}"
IP = "194.163.139.103"


def epoch(text):
    return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


def iso(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def at(hhmm, day="2026-11-25"):
    return f"{day}T{hhmm}:00Z"


def _web(url, outcome, reason, stage="http", code=200, expected=200, marker=True, error=None):
    evidence = {"url": url, "stage": stage, "code": code, "redirect": None,
                "expected_code": expected, "expected_redirect": None,
                "marker_found": marker, "timing_ms": {"total": 120.5}}
    if error:
        evidence["error"] = error
    return outcome, reason, evidence


def document(slot, apex="PASS", checks=("dns", "https", "tls"), next_slots=True,
             registration="PASS", revision=1, tls_days=78, registration_days=None):
    """One probe document for slot (YYYY-MM-DDTHH:MM:00Z).

    apex: PASS (HTTP 200 with marker) or FAIL (HTTP 503). www always has
    the pilot's certificate hostname mismatch. tls_days and
    registration_days set the days left (registration_days None: the
    pilot's recorded registration, 334 days).
    """
    observed = slot[:17] + "05Z"
    rows = []

    def row(check, endpoint, target, outcome, reason, evidence):
        rows.append({"check": check, "endpoint": endpoint, "target": target,
                     "outcome": outcome, "reason": reason, "observed_at": observed,
                     "evidence": evidence})

    if "dns" in checks:
        for host in (DOMAIN, WWW):
            record = {"status": "NOERROR", "answers": [IP], "elapsed_ms": 11.2}
            empty = {"status": "NOERROR", "answers": [], "elapsed_ms": 9.8}
            row("dns", host, None, "PASS", "1 IPv4 and 0 IPv6 addresses",
                {"records": {"A": record, "AAAA": empty, "CNAME": empty}, "addresses": [IP]})
    if "https" in checks:
        if apex == "PASS":
            row("https", DOMAIN, IP, *_web(f"https://{DOMAIN}/", "PASS",
                                          "HTTP 200 with the expected marker"))
        else:
            row("https", DOMAIN, IP, *_web(f"https://{DOMAIN}/", "FAIL",
                                          "Expected HTTP 200, got HTTP 503", code=503,
                                          marker=None))
        row("https", WWW, IP, *_web(f"https://{WWW}/", "BLOCKED", "TLS validation failed",
                                     stage="tls", code=None, expected=None, marker=None,
                                     error="curl: (60) SSL: no alternative certificate "
                                           "subject name matches target host name"))
    if "tls" in checks and tls_days is None:      # apex handshake failed
        row("tls", DOMAIN, IP, "FAIL", "TLS handshake or certificate validation failed",
            {"protocol": None, "expires_at": None, "days_remaining": None,
             "error": "verify error:num=10:certificate has expired"})
    elif "tls" in checks:
        expires = iso(epoch(slot) + tls_days * 86400 + 3600)
        row("tls", DOMAIN, IP, "WARNING" if tls_days < 30 else "PASS",
            f"Certificate expires in {tls_days} days" if tls_days < 30
            else f"Certificate valid for {tls_days} days",
            {"protocol": "TLSv1.3", "expires_at": expires, "days_remaining": tls_days})
        row("tls", WWW, IP, "FAIL", "TLS handshake or certificate validation failed",
            {"protocol": None, "expires_at": None, "days_remaining": None,
             "error": "verify error:num=62:hostname mismatch"})
    if "registration" in checks:
        source = f"https://rdap.verisign.com/com/v1/domain/{DOMAIN}"
        if registration == "PASS" and registration_days is not None:
            row("registration", DOMAIN, None,
                "WARNING" if registration_days < 30 else "PASS",
                f"Registration expires in {registration_days} days" if registration_days < 30
                else f"Registration valid for {registration_days} days",
                {"source": source, "registry_status": ["client transfer prohibited"],
                 "expires_at": iso(epoch(slot) + registration_days * 86400 + 3600),
                 "days_remaining": registration_days})
        elif registration == "PASS":
            row("registration", DOMAIN, None, "PASS", "Registration valid for 334 days",
                {"source": source, "registry_status": ["client transfer prohibited"],
                 "expires_at": "2027-10-26T08:31:31Z", "days_remaining": 334})
        else:
            row("registration", DOMAIN, None, "UNKNOWN", "Registration lookup failed",
                {"source": source, "registry_status": [], "expires_at": None,
                 "days_remaining": None, "error": "curl: (28) Operation timed out"})

    order = [c for c in domain_contract.CHECKS if c in checks]
    nexts = None
    if next_slots:
        step = {"dns": 60, "https": 60, "tls": 3600, "http": 3600, "mail_dns": 3600,
                "registration": 86400}
        nexts = {c: [iso(epoch(slot) + step[c] * k) for k in (1, 2, 3)] for c in order}
    doc = {"schema": "infraguard.domain-observations", "schema_version": 1,
           "producer": {"name": "infraguard-domain-probe", "version": "0.2.0"},
           "probe_label": "local", "config_revision": revision, "next_slots": nexts,
           "domain": DOMAIN, "primary_endpoint": DOMAIN, "endpoints": [DOMAIN, WWW],
           "slot": slot, "started_at": slot, "finished_at": observed,
           "checks": order, "observations": rows}
    problems = domain_contract.validate(doc)
    assert not problems, problems
    return doc
