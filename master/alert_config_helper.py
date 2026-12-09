#!/usr/bin/env python3
"""Root-side writer of the Telegram settings in alerting.conf.

Started by systemd for each connection to infraguard-alerts-config.socket
(Accept=yes; the socket is owned by infraguard-master, mode 0600, so the
panel account cannot connect). The operator API service is the only
client. One JSON line in, one JSON line out:

    {"op": "status"}
    {"op": "set_credentials", "revision": N, "bot_token": "...", "chat_id": "...",
     "master_name": "..."}                  (master_name optional)
    {"op": "set_enabled", "revision": N, "enabled": true|false}
    {"op": "clear_credentials", "revision": N}

Rules:
- alerting.conf stays root:infraguard-master 0640 and is written only by
  alert_config.save() (temporary file, fsync, rename), under an exclusive
  lock, so the CLI and this helper never interleave.
- revision is the number of credential changes (ALERT_CREDENTIAL_REVISION).
  A change must name the revision it saw; a different one is refused
  ("stale_revision"). Credentials changes add 1; enabling or disabling
  does not.
- Saving credentials never sends a message and never changes whether the
  channel is enabled.
- Answers carry only non-secret facts: the revision, enabled, configured
  and the chat ID masked. The token is never echoed, logged or put in an
  error. Nothing in the request is logged.
"""

import json
import os
import pwd
import socket
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import alert_config  # noqa: E402

SERVICE_USER = "infraguard-master"
MAX_REQUEST_BYTES = 4096
READ_TIMEOUT = 5
LOCK_WAIT = 5.0
MAX_REVISION = 999999999


def mask(chat_id):
    digits = chat_id.lstrip("-")
    return "***" + digits[-4:] if len(digits) >= 8 else "***"


def _members(pairs):
    names = [name for name, _ in pairs]
    if len(names) != len(set(names)):
        raise ValueError("duplicate member")
    return dict(pairs)


def parse(raw):
    """The request dict, or None when it is not one of the exact shapes."""
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_members)
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    shapes = {
        "status": set(),
        "set_credentials": {"revision", "bot_token", "chat_id"},
        "set_enabled": {"revision", "enabled"},
        "clear_credentials": {"revision"},
    }
    op = data.get("op")
    if op not in shapes:
        return None
    members = set(data) - {"op"}
    allowed = shapes[op] | ({"master_name"} if op == "set_credentials" else set())
    if not shapes[op] <= members <= allowed:
        return None
    if "revision" in data and not (type(data["revision"]) is int and 0 <= data["revision"] <= MAX_REVISION):
        return None
    if "enabled" in data and type(data["enabled"]) is not bool:
        return None
    for key in ("bot_token", "chat_id", "master_name"):
        if key in data and not isinstance(data[key], str):
            return None
    return data


def _lock(path):
    """The lock `infraguard-alerts setup` takes too (alert_config.acquire_lock)."""
    return alert_config.acquire_lock(path, LOCK_WAIT)


def _state(settings_values):
    token = settings_values["ALERT_TELEGRAM_TOKEN"]
    chat = settings_values["ALERT_TELEGRAM_CHAT_ID"]
    configured = bool(alert_config.TOKEN_PATTERN.fullmatch(token)
                      and alert_config.CHAT_ID_PATTERN.fullmatch(chat))
    return {
        "revision": int(settings_values["ALERT_CREDENTIAL_REVISION"]),
        "enabled": "telegram" in settings_values["ALERT_CHANNELS"].replace(",", " ").split(),
        "configured": configured,
        "masked": mask(chat) if configured else None,
    }


def apply(request, path=None):
    """(reply dict) for one parsed request. Never raises for bad input."""
    path = Path(path or alert_config.CONFIG_FILE)
    try:
        fd = _lock(path)
    except (OSError, TimeoutError):
        return {"ok": False, "code": "busy"}
    try:
        try:
            values = alert_config.read_values(path)
            alert_config.AlertSettings(values)
            current = _state(values)
        except (alert_config.ConfigError, OSError, ValueError):
            return {"ok": False, "code": "config_unreadable"}

        op = request["op"]
        if op == "status":
            return {"ok": True, **current}
        if request["revision"] != current["revision"]:
            return {"ok": False, "code": "stale_revision", "revision": current["revision"]}

        if op == "set_credentials":
            token, chat = request["bot_token"], request["chat_id"]
            name = request.get("master_name")
            if not (alert_config.TOKEN_PATTERN.fullmatch(token)
                    and alert_config.CHAT_ID_PATTERN.fullmatch(chat)
                    and (name is None or alert_config.valid_master_name(name))):
                return {"ok": False, "code": "invalid_request"}
            values.update({"ALERT_TELEGRAM_TOKEN": token, "ALERT_TELEGRAM_CHAT_ID": chat})
            if name is not None:
                values["ALERT_MASTER_NAME"] = name
        elif op == "set_enabled":
            if request["enabled"] and not current["configured"]:
                return {"ok": False, "code": "not_configured"}
            if request["enabled"] == current["enabled"]:
                return {"ok": True, **current, "changed": False}
            values["ALERT_CHANNELS"] = "telegram" if request["enabled"] else ""
        else:  # clear_credentials
            values.update({"ALERT_TELEGRAM_TOKEN": "", "ALERT_TELEGRAM_CHAT_ID": "",
                           "ALERT_CHANNELS": ""})

        if op != "set_enabled":
            if current["revision"] >= MAX_REVISION:
                return {"ok": False, "code": "invalid_request"}
            values["ALERT_CREDENTIAL_REVISION"] = str(current["revision"] + 1)

        try:
            alert_config.save(values, path)
            return {"ok": True, **_state(alert_config.read_values(path)), "changed": True}
        except (alert_config.ConfigError, OSError, ValueError):
            return {"ok": False, "code": "write_failed"}
    finally:
        os.close(fd)


def peer_uid(connection):
    try:
        data = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", data)[1]
    except (OSError, AttributeError):
        return None


def read_request(connection):
    connection.settimeout(READ_TIMEOUT)
    chunks, size = [], 0
    try:
        while True:
            chunk = connection.recv(1024)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_REQUEST_BYTES:
                return None
            chunks.append(chunk)
            if b"\n" in chunk:
                break
    except OSError:
        return None
    return b"".join(chunks).strip()


def serve(connection, allowed_uid, path=None):
    """Answer one connection. Returns the op and result code for logging."""
    if peer_uid(connection) != allowed_uid:
        reply, op = {"ok": False, "code": "forbidden"}, "?"
    else:
        raw = read_request(connection)
        request = parse(raw) if raw is not None else None
        if request is None:
            reply, op = {"ok": False, "code": "invalid_request"}, "?"
        else:
            op, reply = request["op"], apply(request, path)
    try:
        connection.sendall((json.dumps(reply, separators=(",", ":")) + "\n").encode("utf-8"))
    except OSError:
        pass
    return op, reply.get("code", "ok")


def main():
    try:
        allowed = pwd.getpwnam(SERVICE_USER).pw_uid
    except KeyError:
        print("alerts-config: service user missing", file=sys.stderr)
        return 1
    connection = socket.socket(fileno=os.dup(0))
    op, code = serve(connection, allowed)
    print(f"alerts-config: {op} {code}", file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
