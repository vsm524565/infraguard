"""Alerting settings: /etc/infraguard-master/alerting.conf (Master 0.4.0).

One KEY=VALUE per line, as master.conf. The file holds the Telegram bot
token, a secret: it is owned by root, group infraguard-master, mode 0640,
so the alerting service can read it but not change it, and it is written
only by `infraguard-alerts setup` (or by hand). The token is never logged.

Design: docs/architecture/alerting.md.
"""

import contextlib
import fcntl
import grp
import os
import re
import socket
import tempfile
import time
from pathlib import Path

CONFIG_FILE = Path(
    os.environ.get(
        "INFRAGUARD_ALERTING_CONFIG_FILE",
        "/etc/infraguard-master/alerting.conf",
    )
)

SERVICE_GROUP = "infraguard-master"

# Channels this version can send to. Email follows in Master 0.4.1.
SUPPORTED_CHANNELS = ("telegram",)

# Written in this order, with these defaults.
DEFAULTS = {
    "ALERT_CHANNELS": "",
    "ALERT_MASTER_NAME": "",
    "ALERT_TELEGRAM_TOKEN": "",
    "ALERT_TELEGRAM_CHAT_ID": "",
    "ALERT_WARNING_HOLD": "600",
    "ALERT_CRITICAL_HOLD": "0",
    "ALERT_REMINDER_INTERVAL": "86400",
    "ALERT_HEARTBEAT_URL": "",
    "ALERT_CREDENTIAL_REVISION": "0",
}

COMMENTS = {
    "ALERT_CHANNELS": "telegram, or empty for no notifications",
    "ALERT_MASTER_NAME": "first word of every notification",
    "ALERT_TELEGRAM_TOKEN": "secret, from @BotFather; set by infraguard-alerts setup",
    "ALERT_TELEGRAM_CHAT_ID": "chat or group that receives the alerts",
    "ALERT_WARNING_HOLD": "seconds a WARNING must last before it is sent",
    "ALERT_CRITICAL_HOLD": "seconds a CRITICAL must last before it is sent",
    "ALERT_REMINDER_INTERVAL": "seconds between reminders of an open problem; 0 = none",
    "ALERT_HEARTBEAT_URL": "outside monitor pinged every run (https); empty = off",
    "ALERT_CREDENTIAL_REVISION": "counts credential changes; not a secret; add 1 if you edit the token or chat by hand",
}

# Bot tokens look like 123456789:AAH0abc... (Telegram Bot API).
TOKEN_PATTERN = re.compile(r"^[0-9]{5,15}:[A-Za-z0-9_-]{30,64}$")
CHAT_ID_PATTERN = re.compile(r"^-?[0-9]{1,20}$")
HEARTBEAT_URL_PATTERN = re.compile(r"^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~%/?&=+-]*)?$")

MAX_HOLD_SECONDS = 86400
MAX_REMINDER_SECONDS = 30 * 86400


LOCK_WAIT = 5.0


def acquire_lock(path=None, wait=None):
    """An exclusive lock on <config>.lock, shared by every writer: the
    panel's root helper, `infraguard-alerts setup` and anything else that
    changes the file. Returns the descriptor (close it to release);
    TimeoutError after `wait` seconds (default LOCK_WAIT)."""
    wait = LOCK_WAIT if wait is None else wait
    fd = os.open(Path(f"{Path(path or CONFIG_FILE)}.lock"),
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    deadline = time.monotonic() + wait

    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                raise TimeoutError("alerting.conf is being changed") from None
            time.sleep(0.05)


@contextlib.contextmanager
def locked(path=None, wait=None):
    fd = acquire_lock(path, wait)
    try:
        yield
    finally:
        os.close(fd)


class ConfigError(ValueError):
    """alerting.conf has a value that cannot be used."""


def parse(text):
    """KEY=VALUE pairs; blank lines and # comments ignored; one pair of
    surrounding double quotes removed from a value."""
    values = {}

    for line in text.splitlines():
        line = line.strip()

        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        value = value.strip()

        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]

        values[key.strip()] = value

    return values


def _seconds(values, key, maximum):
    raw = values.get(key, DEFAULTS[key])

    if not re.fullmatch(r"[0-9]{1,6}", raw) or int(raw) > maximum:
        raise ConfigError(f"{key} must be a whole number of seconds from 0 to {maximum}.")

    return int(raw)


def valid_master_name(name):
    return (
        0 < len(name) <= 64
        and name.isascii()
        and name.isprintable()
        and '"' not in name
    )


class AlertSettings:
    """Validated alerting settings."""

    def __init__(self, values):
        channels = values.get("ALERT_CHANNELS", "").replace(",", " ").split()

        for channel in channels:
            if channel not in SUPPORTED_CHANNELS:
                raise ConfigError(
                    f"ALERT_CHANNELS: '{channel}' is not available in this version "
                    f"(supported: {', '.join(SUPPORTED_CHANNELS)})."
                )

        self.channels = tuple(dict.fromkeys(channels))
        self.telegram_token = values.get("ALERT_TELEGRAM_TOKEN", "")
        self.telegram_chat_id = values.get("ALERT_TELEGRAM_CHAT_ID", "")

        if "telegram" in self.channels:
            if not TOKEN_PATTERN.fullmatch(self.telegram_token):
                raise ConfigError("ALERT_TELEGRAM_TOKEN is missing or not a bot token.")

            if not CHAT_ID_PATTERN.fullmatch(self.telegram_chat_id):
                raise ConfigError("ALERT_TELEGRAM_CHAT_ID is missing or not a chat ID.")

        name = values.get("ALERT_MASTER_NAME", "")

        if name and not valid_master_name(name):
            raise ConfigError("ALERT_MASTER_NAME must be 1-64 printable characters without quotes.")

        self.master_name = name or socket.gethostname()[:64]

        self.warning_hold = _seconds(values, "ALERT_WARNING_HOLD", MAX_HOLD_SECONDS)
        self.critical_hold = _seconds(values, "ALERT_CRITICAL_HOLD", MAX_HOLD_SECONDS)
        self.reminder_interval = _seconds(values, "ALERT_REMINDER_INTERVAL", MAX_REMINDER_SECONDS)

        self.heartbeat_url = values.get("ALERT_HEARTBEAT_URL", "")

        if self.heartbeat_url and not HEARTBEAT_URL_PATTERN.fullmatch(self.heartbeat_url):
            raise ConfigError("ALERT_HEARTBEAT_URL must be an https:// URL.")

        revision = values.get("ALERT_CREDENTIAL_REVISION", DEFAULTS["ALERT_CREDENTIAL_REVISION"])

        if not re.fullmatch(r"[0-9]{1,9}", revision):
            raise ConfigError("ALERT_CREDENTIAL_REVISION must be a whole number.")

        self.credential_revision = int(revision)

        self.values = {key: values.get(key, default) for key, default in DEFAULTS.items()}

    def secrets(self):
        """Values that must never appear in a log line."""
        return [self.telegram_token] if self.telegram_token else []


def read_values(path=None):
    """Raw values from the file; defaults when it does not exist."""
    path = Path(path or CONFIG_FILE)

    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return dict(DEFAULTS)

    values = dict(DEFAULTS)
    values.update(parse(text))
    return values


def load(path=None):
    """Validated settings; raises ConfigError or OSError."""
    return AlertSettings(read_values(path))


def render(values):
    lines = [
        "# InfraGuard Master alerting (Master 0.4.0).",
        "# Change with: sudo infraguard-alerts setup",
        "# Holds a secret: keep owner root, group infraguard-master, mode 0640.",
        "",
    ]

    for key in DEFAULTS:
        value = values.get(key, DEFAULTS[key])

        if any(character in value for character in "\n\r\""):
            raise ConfigError(f"{key} must be a single line without quotes.")

        if " " in value:
            value = f'"{value}"'

        lines.append(f"# {COMMENTS[key]}")
        lines.append(f"{key}={value}")

    return "\n".join(lines) + "\n"


def save(values, path=None):
    """Validate and write the settings atomically: a temporary file in
    the same directory, mode 0640, group infraguard-master when run as
    root, flushed to disk, then renamed over the old file."""
    path = Path(path or CONFIG_FILE)
    merged = dict(DEFAULTS)
    merged.update(values)

    AlertSettings(merged)  # refuse to save settings the service could not use
    content = render(merged)

    fd, temp = tempfile.mkstemp(prefix=".alerting.conf.", dir=path.parent)

    try:
        os.fchmod(fd, 0o640)

        if os.geteuid() == 0:
            try:
                os.fchown(fd, 0, grp.getgrnam(SERVICE_GROUP).gr_gid)
            except KeyError:
                pass

        with os.fdopen(fd, "w", encoding="utf-8") as file:
            fd = None
            file.write(content)
            file.flush()
            os.fsync(file.fileno())

        os.replace(temp, path)
        temp = None
    finally:
        if fd is not None:
            os.close(fd)

        if temp is not None:
            Path(temp).unlink(missing_ok=True)
