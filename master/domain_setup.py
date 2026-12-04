"""Domain setup preview. Design: docs/architecture/domain-setup-api.md.

The Add domain wizard sends a draft. preview() normalizes it to an
infraguard.domain-config v1 document and checks it with the dispatcher's
own rules, so Python never reimplements cron or zone handling:

    domain-dispatch.sh next --schedule EXPR --timezone TZ --count 3 --after T
    domain-dispatch.sh validate --config <temporary copy>

Nothing is saved: the configuration is written only to a scratch
directory that is removed afterwards. No crontab is touched and nothing
is sent to Telegram; Telegram settings are checked by shape only.

    preview(draft, now=None)       -> result
    preview_body(body, now=None)   -> result, for a raw request body

Every result has the same keys:

    {"valid": bool,
     "errors": {"domain": [], "schedules": [], "notifications": [], "review": []},
     "config": {... v1 ...} or None,
     "target": {"url": "https://example.com/", "hostnames": [...]} or None,
     "notifications": {"channel": "none"} or {"channel": "telegram", ...} or None,
     "next_runs": {"dns": [{"slot": "...Z", "local": "..."}], "tls": [], ...}}

Errors are keyed by the wizard step that owns the field; "review" holds
problems with the request or the preview itself. A disabled check has an
empty list of next runs.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from alert_config import CHAT_ID_PATTERN

SCHEMA = "infraguard.domain-config"
SCHEMA_VERSION = 1
DISPATCH = Path(__file__).resolve().parents[1] / "domain-monitor" / "domain-dispatch.sh"

MAX_DRAFT_BYTES = 16384
MAX_OUTPUT_BYTES = 65536
CALL_TIMEOUT = 5          # seconds per dispatcher call
TOTAL_TIMEOUT = 15        # seconds for the whole preview
PREVIEW_COUNT = 3

STEPS = ("domain", "schedules", "notifications", "review")
CHECKS = ("dns", "https", "tls", "http", "mail_dns", "registration")
DEFAULT_SCHEDULES = {
    "dns": "* * * * *",
    "https": "* * * * *",
    "tls": "0 * * * *",
    "http": "15 * * * *",
    "mail_dns": "30 * * * *",
    "registration": "0 9 * * *",
}
DRAFT_KEYS = ("domain", "include_www", "timezone", "checks", "notifications")
CHECK_KEYS = ("enabled", "schedule")
NOTIFICATION_KEYS = ("channel", "connection", "destination", "notify_on_recovery")

# Same rules as domain-dispatch.sh (domain) and schedule.sh (zone name shape).
DOMAIN_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.com")
ZONE_RE = re.compile(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*")
SCHEDULE_RE = re.compile(r"[ -~]{1,100}")      # one line of printable ASCII
CONNECTION_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
SLOT_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:00Z")
LOCAL_RE = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} [A-Za-z0-9+-]{1,10}")


class _Errors:
    def __init__(self):
        self.by_step = {step: [] for step in STEPS}

    def add(self, step, message):
        if message not in self.by_step[step]:
            self.by_step[step].append(message)

    def any(self, *steps):
        return any(self.by_step[step] for step in (steps or STEPS))


def _result(errors, config=None, target=None, notifications=None, next_runs=None):
    return {"valid": not errors.any(), "errors": errors.by_step, "config": config,
            "target": target, "notifications": notifications, "next_runs": next_runs or {}}


def _unknown(value, allowed, path, step, errors):
    for key in value:
        if key not in allowed:
            # The name is shown, never the value: it could be a secret.
            errors.add(step, f"{path}{str(key)[:40]}: unknown field")


# ------------------------------------------------------------ normalization

def _domain(draft, errors):
    raw = draft.get("domain")
    if not isinstance(raw, str) or not raw.strip():
        errors.add("domain", "domain: enter the domain name")
        return None
    if not raw.isascii():
        # Checked before lower(): it maps some non-ASCII letters to ASCII ones.
        errors.add("domain", "domain: must be a registered .com name such as example.com")
        return None
    name = raw.strip().lower()
    if name.endswith("."):
        name = name[:-1]
    if len(name) > 253:
        errors.add("domain", "domain: longer than 253 characters")
        return None
    if "/" in name or ":" in name:
        errors.add("domain", "domain: enter a host name such as example.com, not a URL")
        return None
    if name.startswith("www.") and name.count(".") >= 2:
        errors.add("domain", "domain: enter the name without www; use include_www for www")
        return None
    if not DOMAIN_RE.fullmatch(name):
        errors.add("domain", "domain: must be a registered .com name such as example.com")
        return None
    return name


def _checks(draft, errors):
    raw = draft.get("checks", {})
    if not isinstance(raw, dict):
        errors.add("schedules", "checks: must be an object")
        return None
    _unknown(raw, CHECKS, "checks.", "schedules", errors)
    checks = {}
    for name in CHECKS:
        entry = raw.get(name, {})
        path = f"checks.{name}"
        if not isinstance(entry, dict):
            errors.add("schedules", f"{path}: must be an object")
            continue
        _unknown(entry, CHECK_KEYS, f"{path}.", "schedules", errors)
        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            errors.add("schedules", f"{path}.enabled: must be true or false")
            continue
        if name == "https" and not enabled:
            errors.add("schedules", f"{path}.enabled: primary HTTPS cannot be disabled")
            continue
        schedule = entry.get("schedule", DEFAULT_SCHEDULES[name])
        if not isinstance(schedule, str) or not SCHEDULE_RE.fullmatch(schedule.strip() or "\n"):
            errors.add("schedules", f"{path}.schedule: one line of up to 100 characters")
            continue
        checks[name] = {"enabled": enabled, "schedule": " ".join(schedule.split())}
    return checks


def _timezone(draft, errors):
    zone = draft.get("timezone", "UTC")
    if not isinstance(zone, str) or len(zone.strip()) > 64 or not ZONE_RE.fullmatch(zone.strip()):
        errors.add("schedules", "timezone: must be a zone name such as Europe/London")
        return None
    return zone.strip()


def _notifications(draft, errors):
    raw = draft.get("notifications")
    if raw is None:
        return {"channel": "none"}
    if not isinstance(raw, dict):
        errors.add("notifications", "notifications: must be an object")
        return None
    _unknown(raw, NOTIFICATION_KEYS, "notifications.", "notifications", errors)
    channel = raw.get("channel", "none")
    if channel == "none":
        # Telegram fields kept by the wizard after switching back are dropped.
        return {"channel": "none"}
    if channel != "telegram":
        errors.add("notifications", "notifications.channel: must be none or telegram")
        return None
    connection = raw.get("connection", "default")
    destination = raw.get("destination")
    recovery = raw.get("notify_on_recovery", True)
    if not isinstance(connection, str) or not CONNECTION_RE.fullmatch(connection):
        errors.add("notifications", "notifications.connection: must name a bot connection "
                   "(lowercase letters, digits, - or _)")
    if not isinstance(destination, str) or not CHAT_ID_PATTERN.fullmatch(destination.strip()):
        errors.add("notifications", "notifications.destination: must be a Telegram chat ID "
                   "such as -1001234567890")
    if not isinstance(recovery, bool):
        errors.add("notifications", "notifications.notify_on_recovery: must be true or false")
    if errors.any("notifications"):
        return None
    return {"channel": "telegram", "connection": connection,
            "destination": destination.strip(), "notify_on_recovery": recovery}


def normalize(draft):
    """(config, target, notifications, errors) for a draft. Each part is
    None when its own fields have errors."""
    errors = _Errors()
    if not isinstance(draft, dict):
        errors.add("review", "draft: must be a JSON object")
        return None, None, None, errors
    _unknown(draft, DRAFT_KEYS, "", "review", errors)
    domain = _domain(draft, errors)
    include_www = draft.get("include_www", True)
    if not isinstance(include_www, bool):
        errors.add("domain", "include_www: must be true or false")
    zone = _timezone(draft, errors)
    checks = _checks(draft, errors)
    notifications = _notifications(draft, errors)

    config = target = None
    if domain and isinstance(include_www, bool):
        hostnames = [domain] + ([f"www.{domain}"] if include_www else [])
        target = {"url": f"https://{domain}/", "hostnames": hostnames}
    if target and zone and checks is not None and not errors.any("domain", "schedules"):
        config = {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "timezone": zone,
                  "domains": [{"domain": domain, "include_www": include_www, "checks": checks}]}
    return config, target, notifications, errors


# --------------------------------------------------------- dispatcher calls

def _stop_group(process):
    """SIGKILL the call's whole process group (bash, jq, date), then collect it."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _run(scratch, deadline, *args):
    """Run the fixed dispatcher without a shell. Returns (status, stdout,
    stderr); status is "timeout" or "error" when it did not finish normally."""
    remaining = min(CALL_TIMEOUT, deadline - time.monotonic())
    if remaining <= 0:
        return "timeout", "", ""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C",
           "TMPDIR": scratch, "INFRAGUARD_CONFIG_DIR": scratch,
           "INFRAGUARD_STATE_DIR": os.path.join(scratch, "state")}
    try:
        process = subprocess.Popen(
            [str(DISPATCH), *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=env, cwd=scratch, start_new_session=True)
    except OSError:
        return "error", "", ""
    try:
        stdout, stderr = process.communicate(timeout=remaining)
    except subprocess.TimeoutExpired:
        _stop_group(process)
        return "timeout", "", ""
    except BaseException:
        _stop_group(process)
        raise
    try:
        return process.returncode, stdout.decode("utf-8"), stderr.decode("utf-8")
    except UnicodeDecodeError:
        return "malformed", "", ""


def _problem(stderr):
    """First line of a dispatcher refusal, without its program prefix."""
    line = (stderr.strip().splitlines() or ["refused"])[0]
    return line.removeprefix("domain-dispatch: ")[:200]


def _parse_next(stdout, schedule, zone):
    """The runs list from `next` output, or None when it is malformed."""
    if len(stdout) > MAX_OUTPUT_BYTES:
        return None
    try:
        output = json.loads(stdout)
    except ValueError:
        return None
    if (not isinstance(output, dict) or output.get("schedule") != schedule
            or output.get("timezone") != zone or not isinstance(output.get("runs"), list)
            or len(output["runs"]) > PREVIEW_COUNT):
        return None
    runs = []
    for run in output["runs"]:
        if (not isinstance(run, dict) or set(run) != {"slot", "local"}
                or not isinstance(run["slot"], str) or not SLOT_RE.fullmatch(run["slot"])
                or not isinstance(run["local"], str) or not LOCAL_RE.fullmatch(run["local"])):
            return None
        runs.append({"slot": run["slot"], "local": run["local"]})
    if [run["slot"] for run in runs] != sorted({run["slot"] for run in runs}):
        return None
    return runs


def _call_failed(status, errors):
    if status == "timeout":
        errors.add("review", "The schedule check timed out. Try again.")
    else:
        errors.add("review", "The schedule check is unavailable.")


def _previews(config, after, scratch, deadline, errors):
    """Next runs per check from `next`. Schedules shared by checks are
    previewed once."""
    zone = config["timezone"]
    checks = config["domains"][0]["checks"]
    cache, next_runs = {}, {}
    for name in CHECKS:
        if not checks[name]["enabled"]:
            next_runs[name] = []
            continue
        schedule = checks[name]["schedule"]
        if schedule not in cache:
            status, stdout, stderr = _run(scratch, deadline, "next", "--schedule", schedule,
                                          "--timezone", zone, "--count", str(PREVIEW_COUNT),
                                          "--after", after)
            if status == 0:
                runs = _parse_next(stdout, schedule, zone)
                cache[schedule] = ("ok", runs) if runs is not None else ("malformed", None)
            elif status == "malformed":
                cache[schedule] = ("malformed", None)
            elif status == 2:
                cache[schedule] = ("refused", _problem(stderr))
            else:
                cache[schedule] = ("failed", status)
        kind, value = cache[schedule]
        if kind == "ok":
            next_runs[name] = value
            if not value:
                errors.add("schedules", f"checks.{name}.schedule: '{schedule}' has no run "
                           "in the next 100 days")
        elif kind == "refused":
            if value.startswith("unknown timezone"):
                errors.add("schedules", f"timezone: unknown zone '{zone}'")
            else:
                errors.add("schedules", f"checks.{name}.schedule: '{schedule}': {value}")
        elif kind == "malformed":
            errors.add("review", "The schedule check returned unexpected output.")
        else:
            _call_failed(value, errors)
    return next_runs


def _validate(config, scratch, deadline, errors):
    path = os.path.join(scratch, "domains.json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump(config, file)
    status, stdout, stderr = _run(scratch, deadline, "validate", "--config", path)
    if status == 0:
        if not stdout.startswith("Configuration is valid:"):
            errors.add("review", "The configuration check returned unexpected output.")
    elif status == "malformed":
        errors.add("review", "The configuration check returned unexpected output.")
    elif status == 2:
        for line in stderr.strip().splitlines()[:20]:
            line = line[:200]
            if re.match(r"domains\[\d+\]\.(domain|include_www)\b", line):
                errors.add("domain", line)
            elif line.startswith("timezone") or re.match(r"domains\[\d+\]\.checks\b", line) \
                    or " schedule '" in line:
                errors.add("schedules", line)
            else:
                errors.add("review", line)
        if not errors.any():
            errors.add("review", "The configuration check refused the setup.")
    else:
        _call_failed(status, errors)


# ------------------------------------------------------------------ preview

def preview(draft, now=None):
    """Normalize and check one draft. Saves nothing."""
    config, target, notifications, errors = normalize(draft)
    if config is None:
        return _result(errors, None, target, notifications)
    now = time.time() if now is None else now
    after = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(now))
    deadline = time.monotonic() + TOTAL_TIMEOUT
    scratch = tempfile.mkdtemp(prefix="infraguard-setup-")
    try:
        next_runs = _previews(config, after, scratch, deadline, errors)
        # validate repeats what next already refused, so it runs only on a clean preview.
        if not errors.any("schedules", "review"):
            _validate(config, scratch, deadline, errors)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return _result(errors, config, target, notifications, next_runs)


def preview_body(body, now=None):
    """preview() for a raw request body (bytes or str) of at most MAX_DRAFT_BYTES."""
    if isinstance(body, str):
        body = body.encode("utf-8")
    errors = _Errors()
    if not isinstance(body, bytes) or len(body) > MAX_DRAFT_BYTES:
        errors.add("review", f"draft: larger than {MAX_DRAFT_BYTES} bytes")
        return _result(errors)
    try:
        draft = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        errors.add("review", "draft: not valid JSON")
        return _result(errors)
    return preview(draft, now)
