#!/usr/bin/env python3
"""Deliver one domain observation document to the InfraGuard Master.

The dispatcher's spool runs this once per document, with the document on
standard input (domain-monitor/spool.sh, INFRAGUARD_DOMAIN_SUBMITTER):

    domain-submit.py              submit standard input
    domain-submit.py init-key     create the probe key pair if missing and
                                  print the public key, for
                                  master/domain-probes.sh add on the Master

Exit status, as the spool expects:
    0   accepted by the Master (also a duplicate, or a slot too old to use)
    75  Master unreachable, busy or failing: keep the document, retry later
    78  setup problem: no key or URL here, or the Master does not accept
        this probe (403: not registered, wrong key, domain not assigned,
        clock off). Keep the document; the dispatcher logs an ERROR
    1   the Master refused this document itself (400, 413): the spool
        deletes it

Configuration: ${INFRAGUARD_DOMAIN_PROBE_CONF:-/etc/infraguard/domain-probe.conf}
    MASTER_URL=http://master.example:8080
    PROBE_ID=local-1
    PRIVATE_KEY=/etc/infraguard/domain-probe.key     (optional, this default)
"""

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

PROTOCOL = "infraguard.domain-results/1"
MAX_DOCUMENT_BYTES = 200000      # leaves room in the Master's 256 KiB body limit
SEND_TIMEOUT = 15                # the spool allows 30 s per document
EX_OK, EX_REFUSED, EX_TEMPFAIL, EX_CONFIG = 0, 1, 75, 78
CONF = Path(os.environ.get("INFRAGUARD_DOMAIN_PROBE_CONF", "/etc/infraguard/domain-probe.conf"))
DEFAULT_KEY = "/etc/infraguard/domain-probe.key"


def fail(code, message):
    print(f"domain-submit: {message}", file=sys.stderr)
    sys.exit(code)


def read_config():
    try:
        lines = CONF.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        fail(EX_CONFIG, f"cannot read {CONF}: {error.strerror}")
    config = {}
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            config[key.strip()] = value.strip().strip('"')
    url = config.get("MASTER_URL", "")
    if not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?", url):
        fail(EX_CONFIG, f"MASTER_URL in {CONF} must look like http://host:8080 (no path)")
    probe_id = config.get("PROBE_ID", "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", probe_id):
        fail(EX_CONFIG, f"PROBE_ID in {CONF} must be 1-32 lowercase letters, digits or dashes")
    return url, probe_id, Path(config.get("PRIVATE_KEY", DEFAULT_KEY))


def sign(key, message):
    with tempfile.TemporaryDirectory() as temp:
        source = Path(temp) / "message"
        source.write_text(message, encoding="utf-8")
        try:
            result = subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", str(key),
                                     "-in", str(source)],
                                    capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            fail(EX_CONFIG, f"signing failed: {error}")
    if result.returncode or not result.stdout:
        fail(EX_CONFIG, f"signing with {key} failed: {result.stderr.decode(errors='replace').strip()}")
    return base64.b64encode(result.stdout).decode("ascii")


def submit():
    url, probe_id, key = read_config()
    if not key.is_file():
        fail(EX_CONFIG, f"private key {key} not found; run: domain-submit.py init-key")
    raw = sys.stdin.buffer.read(MAX_DOCUMENT_BYTES + 1)
    if len(raw) > MAX_DOCUMENT_BYTES:
        fail(EX_REFUSED, f"document larger than {MAX_DOCUMENT_BYTES} bytes")
    try:
        document = raw.decode("utf-8").strip()
        json.loads(document)
    except ValueError:
        fail(EX_REFUSED, "document is not valid UTF-8 JSON")

    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    body = json.dumps({
        "protocol": PROTOCOL, "probe_id": probe_id, "timestamp": stamp, "document": document,
        "signature": {"algorithm": "Ed25519",
                      "value": sign(key, f"{PROTOCOL}|{probe_id}|{stamp}|{document}")},
    }).encode("utf-8")
    request = urllib.request.Request(f"{url}/api/v1/domain-results", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
    # No proxy: the Master is reached directly, as the Agent does.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=SEND_TIMEOUT) as response:
            response.read(65536)
            return EX_OK
    except urllib.error.HTTPError as error:
        reason = error.read(2048).decode("utf-8", errors="replace")
        try:
            reason = json.loads(reason).get("reason", reason)
        except (ValueError, AttributeError):
            pass
        if error.code in (408, 429) or error.code >= 500:
            fail(EX_TEMPFAIL, f"Master answered {error.code}: {reason}")
        if error.code == 403:
            # About this probe, not this document: keep it until fixed.
            fail(EX_CONFIG, f"Master does not accept this probe (403): {reason}")
        fail(EX_REFUSED, f"Master refused the document ({error.code}): {reason}")
    except (urllib.error.URLError, OSError) as error:
        fail(EX_TEMPFAIL, f"Master unreachable: {getattr(error, 'reason', error)}")


def init_key():
    _, _, key = read_config()
    public = key.with_suffix(".pub")
    if not key.exists():
        old = os.umask(0o077)
        try:
            subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(key)],
                           check=True, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as error:
            fail(EX_CONFIG, f"cannot create {key}: {error}")
        finally:
            os.umask(old)
    result = subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout"],
                            capture_output=True, text=True, timeout=10, check=False)
    if result.returncode:
        fail(EX_CONFIG, f"cannot read {key}: {result.stderr.strip()}")
    public.write_text(result.stdout, encoding="ascii")
    print(result.stdout, end="")
    print(f"Register it on the Master: domain-probes.sh add PROBE_ID --public-key {public.name} "
          "--domain DOMAIN", file=sys.stderr)
    return EX_OK


if __name__ == "__main__":
    if sys.argv[1:] == ["init-key"]:
        sys.exit(init_key())
    if sys.argv[1:]:
        fail(EX_CONFIG, "usage: domain-submit.py [init-key]")
    sys.exit(submit())
