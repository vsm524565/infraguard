#!/usr/bin/env python3
"""Watch public DNS, web endpoints, and registration for one .com domain."""

import argparse
import concurrent.futures
import datetime as dt
import json
import math
import re
import signal
import socket
import ssl
import subprocess
import time
from urllib.parse import urljoin


def command(*args, timeout=12):
    try:
        return subprocess.run(args, capture_output=True, encoding="utf-8",
                              errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", f"{args[0]} timed out")


def dns(name, record):
    started = time.monotonic()
    result = command("dig", "+time=3", "+tries=1", "+noall", "+comments",
                     "+answer", "-q", name, "-t", record)
    match = re.search(r"status: ([A-Z]+)", result.stdout)
    values = [line.split(None, 4)[4] for line in result.stdout.splitlines()
              if not line.startswith(";") and len(line.split(None, 4)) == 5
              and line.split()[3] == record]
    return {"status": match[1] if match else "ERROR", "answers": values,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
            **({"error": (result.stderr or result.stdout).strip()} if not match else {})}


def certificate(host, ip):
    try:
        with socket.create_connection((ip, 443), timeout=5) as conn:
            with ssl.create_default_context().wrap_socket(conn, server_hostname=host) as tls:
                cert = tls.getpeercert()
                expiry = dt.datetime.fromtimestamp(
                    ssl.cert_time_to_seconds(cert["notAfter"]), dt.timezone.utc)
                remaining = (expiry - dt.datetime.now(dt.timezone.utc)).days
                return {"status": "WARNING" if remaining < 30 else "PASS",
                        "protocol": tls.version(), "expires_at": expiry.isoformat(),
                        "days_remaining": remaining}
    except (OSError, ValueError) as exc:
        return {"status": "FAIL", "error": str(exc)}


def web(host, ip, scheme, expected_status, expected_redirect=None, marker=None):
    port = 443 if scheme == "https" else 80
    url = f"{scheme}://{host}/"
    address = f"[{ip}]" if ":" in ip else ip
    result = command("curl", "--silent", "--show-error", "--noproxy", "*",
                     "--connect-timeout", "5", "--max-time", "10",
                     "--max-filesize", "1048576", "--resolve", f"{host}:{port}:{address}",
                     "--write-out", "\n%{json}", url)
    body, _, metrics = result.stdout.rpartition("\n")
    data = json.loads(metrics) if metrics else {}
    status = data.get("http_code") or None
    redirect = data.get("redirect_url") or None
    marker_found = marker in body if marker and not result.returncode else None
    if result.returncode:
        verdict = "FAIL"
    elif expected_redirect:
        verdict = "PASS" if (status in (301, 302, 303, 307, 308)
                             and redirect and urljoin(url, redirect) == expected_redirect) else "FAIL"
    elif expected_status is None:
        verdict = "OBSERVED"
    else:
        verdict = "PASS" if status == expected_status and marker_found is not False else "FAIL"
    return {"status": verdict, "code": status, "redirect": redirect,
            "expected_code": expected_status, "expected_redirect": expected_redirect,
            "marker_found": marker_found,
            "timing_ms": {key.removeprefix("time_"): round(data[key] * 1000, 1)
                          for key in ("time_connect", "time_appconnect",
                                      "time_starttransfer", "time_total") if key in data},
            **({"error": result.stderr.strip()} if result.returncode else {})}


def endpoint(host, ip, args):
    tls = certificate(host, ip)
    apex = host == args.domain
    redirect = f"https://{args.domain}/"
    return {
        "tls": tls,
        "https": (
            web(host, ip, "https", 200 if apex else None,
                redirect if not apex and args.require_www_redirect else None,
                args.marker if apex else None)
            if tls["status"] != "FAIL" else {"status": "BLOCKED", "reason": "TLS validation failed"}
        ),
        "http": web(host, ip, "http", None, redirect if args.require_http_redirect else None),
    }


def registration(domain):
    url = f"https://rdap.verisign.com/com/v1/domain/{domain}"
    checked = dt.datetime.now(dt.timezone.utc).isoformat()
    try:
        result = command("curl", "-fsS", "--max-time", "10", url)
        if result.returncode:
            return {"status": "UNKNOWN", "source": url, "checked_at": checked,
                    "error": result.stderr.strip()}
        data = json.loads(result.stdout)
        expiry = next((event["eventDate"] for event in data.get("events", [])
                       if event.get("eventAction") == "expiration"), None)
        remaining = ((dt.datetime.fromisoformat(expiry.replace("Z", "+00:00"))
                      - dt.datetime.now(dt.timezone.utc)).days if expiry else None)
        return {"status": ("UNKNOWN" if remaining is None else "WARNING" if remaining < 30
                           else "PASS"), "source": url, "checked_at": checked,
                "registry_status": data.get("status", []), "expires_at": expiry,
                "days_remaining": remaining}
    except (ValueError, KeyError) as exc:
        return {"status": "UNKNOWN", "source": url, "checked_at": checked, "error": str(exc)}


def check(args, executor):
    hosts = [args.domain, f"www.{args.domain}"]
    queries = [(host, record) for host in hosts for record in ("A", "AAAA", "CNAME")]
    queries += [(args.domain, record) for record in ("NS", "MX", "TXT", "CAA", "DS")]
    queries += [(f"_dmarc.{args.domain}", "TXT")]
    queries += [(f"{selector}._domainkey.{args.domain}", "TXT") for selector in args.dkim_selector]
    pending_dns = {key: executor.submit(dns, *key) for key in queries}
    records = {}
    for (name, record), future in pending_dns.items():
        records.setdefault(name, {})[record] = future.result()
    jobs = {}
    for host in hosts:
        for family in ("A", "AAAA"):
            for ip in records[host][family]["answers"]:
                jobs[host, ip] = executor.submit(endpoint, host, ip, args)
    web_results = {host: {} for host in hosts}
    for (host, ip), future in jobs.items():
        web_results[host][ip] = future.result()
    for host, results in web_results.items():
        if not results:
            results["status"] = "BLOCKED"
            results["reason"] = "No IPv4 or IPv6 address returned by DNS"
    primary = [web_results[host][ip] for host, ip in jobs if host == args.domain]
    outcomes = [entry["https"]["status"] for entry in primary]
    if not outcomes or all(status != "PASS" for status in outcomes):
        status = "DOWN"
    elif (any(status != "PASS" for status in outcomes)
          or any(entry["tls"]["status"] == "WARNING" for entry in primary)):
        status = "DEGRADED"
    else:
        status = "UP"
    return {"primary_status": status, "dns": records, "web": web_results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--domain", default="vivekshyamm.com")
    parser.add_argument("--interval", type=float, default=60, help="Seconds between cycle starts")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--marker", help="Text expected in the apex HTTPS response")
    parser.add_argument("--dkim-selector", action="append", default=[])
    parser.add_argument("--require-http-redirect", action="store_true")
    parser.add_argument("--require-www-redirect", action="store_true")
    args = parser.parse_args()
    args.domain = args.domain.lower().rstrip(".")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.com", args.domain):
        parser.error("--domain must be a registered .com name")
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("--interval must be a finite positive number")
    if any(not re.fullmatch(r"[\w.-]+", selector, re.ASCII) for selector in args.dkim_selector):
        parser.error("--dkim-selector must be a DNS label or dotted selector")
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        rdap_due = 0
        while True:
            started = time.monotonic()
            checked_at = dt.datetime.now(dt.timezone.utc).isoformat()
            rdap = executor.submit(registration, args.domain) if started >= rdap_due else None
            report = check(args, executor)
            if rdap:
                registration_result = rdap.result()
                rdap_due = started + (900 if registration_result["status"] == "UNKNOWN" else 86400)
            print(json.dumps({"checked_at": checked_at, "domain": args.domain, **report,
                              "registration": registration_result}), flush=True)
            if args.once:
                return
            time.sleep(max(0, args.interval - (time.monotonic() - started)))


if __name__ == "__main__":
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    try:
        main()
    except KeyboardInterrupt:
        pass
