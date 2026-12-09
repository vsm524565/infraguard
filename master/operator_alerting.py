"""Operator API actions for the Telegram settings (docs/architecture/alerting.md).

    GET  /api/v1/operator/alerting/telegram
    POST /api/v1/operator/alerting/telegram/credentials  {revision, bot_token, chat_id, master_name?}
    POST /api/v1/operator/alerting/telegram/enabled      {revision, enabled, acknowledge_backlog?}
    POST /api/v1/operator/alerting/telegram/test         {revision}
    POST /api/v1/operator/alerting/telegram/clear        {revision}

This service runs as infraguard-master with no network and cannot read or
write alerting.conf. Changes go to the root helper over its Unix socket
(alert_config_helper.py); a test is queued as a file for the alert engine
(alert_test_queue.py). Rules:

- the actor is the socket peer's user ID, never the request;
- the bot token is write-only: it goes to the helper and nowhere else. It
  is never logged, audited, answered, or part of an error message;
- saving credentials sends nothing and does not change enabled;
- enabling announces every open problem that was never notified (the
  engine does that for a newly enabled channel), so a request that would
  do so is refused (409 backlog_unacknowledged, with the count) until
  acknowledge_backlog is true;
- every change is an append-only audit line (operator-actions.jsonl).
"""

import json
import os
import socket
import time
from pathlib import Path

import alert_config
import alert_test_queue
import operator_actions
import operator_view

PREFIX = "/api/v1/operator/alerting/telegram"
KINDS = ("credentials", "enabled", "test", "clear")
MAX_BODY_BYTES = 2048
HELPER_SOCKET = os.environ.get("INFRAGUARD_ALERT_HELPER_SOCKET", "/run/infraguard-alerts-config.sock")
HELPER_TIMEOUT = 8
MAX_REPLY_BYTES = 4096
MAX_REVISION = 999999999

api = operator_actions.api
failure = operator_actions.failure


def _members(pairs):
    return operator_actions._unique_members(pairs)


def parse_body(content_type, body, kind):
    """(data, None) or (None, (status, body)). Exact members per kind."""
    media, _, params = (content_type or "").partition(";")
    if media.strip().lower() != operator_actions.MEDIA_TYPE or params.strip().lower() not in ("", "charset=utf-8"):
        return None, failure(415, "unsupported_media_type", "Send the body as application/json.")
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_members)
    except (UnicodeDecodeError, ValueError):
        return None, failure(400, "invalid_request", "The body is not valid JSON.")
    required = {"credentials": {"revision", "bot_token", "chat_id"}, "enabled": {"revision", "enabled"},
                "test": {"revision"}, "clear": {"revision"}}[kind]
    optional = {"credentials": {"master_name"}, "enabled": {"acknowledge_backlog"}}.get(kind, set())
    if not isinstance(data, dict) or not required <= set(data) <= required | optional:
        return None, failure(400, "invalid_request", "The body does not have the members this action takes.")
    revision = data["revision"]
    if type(revision) is not int or not 0 <= revision <= MAX_REVISION:
        return None, failure(400, "invalid_request", "revision must be a whole number.")
    if kind == "credentials":
        token, chat, name = data["bot_token"], data["chat_id"], data.get("master_name")
        # The values are never echoed, so the message names only the member.
        if not isinstance(token, str) or not alert_config.TOKEN_PATTERN.fullmatch(token):
            return None, failure(400, "invalid_request", "bot_token is not a bot token.")
        if not isinstance(chat, str) or not alert_config.CHAT_ID_PATTERN.fullmatch(chat):
            return None, failure(400, "invalid_request", "chat_id is not a chat ID.")
        if name is not None and (not isinstance(name, str) or not alert_config.valid_master_name(name)):
            return None, failure(400, "invalid_request", "master_name must be 1-64 printable characters without quotes.")
    if kind == "enabled":
        if type(data["enabled"]) is not bool or not isinstance(data.get("acknowledge_backlog", False), bool):
            return None, failure(400, "invalid_request", "enabled and acknowledge_backlog must be true or false.")
    return data, None


def call_helper(request, socket_path=None):
    """The helper's reply dict, or None when it cannot be used."""
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(HELPER_TIMEOUT)
    try:
        connection.connect(socket_path or HELPER_SOCKET)
        connection.sendall((json.dumps(request, separators=(",", ":")) + "\n").encode("utf-8"))
        connection.shutdown(socket.SHUT_WR)
        chunks, size = [], 0
        while True:
            chunk = connection.recv(1024)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_REPLY_BYTES:
                return None
            chunks.append(chunk)
        reply = json.loads(b"".join(chunks).decode("utf-8"))
    except (OSError, ValueError):
        return None
    finally:
        connection.close()
    return reply if isinstance(reply, dict) and type(reply.get("ok")) is bool else None


def credentials_block(reply):
    return {"state": "configured" if reply.get("configured") else "unset",
            "revision": reply["revision"], "enabled": bool(reply.get("enabled")),
            "masked": reply.get("masked")}


def _refusal(reply):
    """(status, body) for a helper answer that is not ok."""
    if reply is None:
        return failure(503, "helper_unavailable", "The settings helper cannot be reached.")
    code = reply.get("code")
    extra = {"revision": reply["revision"]} if type(reply.get("revision")) is int else {}
    table = {
        "stale_revision": (409, "The credentials changed since this page was loaded; reload it."),
        "not_configured": (409, "No Telegram credentials are saved."),
        "invalid_request": (400, "The settings are not valid."),
        "busy": (503, "The settings are being changed; try again."),
    }
    if code in table:
        status, message = table[code]
        return failure(status, code, message, **extra)
    return failure(503, "config_unavailable", "The alerting settings cannot be changed now.")


def backlog_count(state_dir):
    """Open problems that were never notified: what enabling announces."""
    directory = Path(state_dir) / "alerts" / "incidents" / "open"
    count = 0
    for path in directory.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("state") == "open" and not record.get("notified"):
            count += 1
    return count


def _audit(state_dir, uid, action, now, **fields):
    event = {"action": action, "incident_id": None, "actor_uid": uid,
             "actor": operator_actions.username(uid), "time": operator_view.iso(now), **fields}
    return operator_actions.append_audit(Path(state_dir) / "alerts", event)


def get(state_dir, now=None, socket_path=None):
    reply = call_helper({"op": "status"}, socket_path)
    credentials = (credentials_block(reply) if reply and reply.get("ok") and type(reply.get("revision")) is int
                   else {"state": "unavailable", "revision": None, "enabled": None, "masked": None})
    return 200, {"api_version": operator_view.API_VERSION,
                 "telegram": {"credentials": credentials, "test": alert_test_queue.summary(state_dir)}}


def act(state_dir, kind, data, uid, now=None, socket_path=None):
    """(status, body) for one validated POST."""
    now = time.time() if now is None else now
    if kind == "test":
        return _test(state_dir, data, uid, now, socket_path)
    if kind == "credentials":
        request = {"op": "set_credentials", "revision": data["revision"],
                   "bot_token": data["bot_token"], "chat_id": data["chat_id"]}
        if "master_name" in data:
            request["master_name"] = data["master_name"]
        action = "telegram_credentials"
    elif kind == "clear":
        request, action = {"op": "clear_credentials", "revision": data["revision"]}, "telegram_clear"
    else:
        count = backlog_count(state_dir) if data["enabled"] else 0
        if count and not data.get("acknowledge_backlog"):
            return failure(409, "backlog_unacknowledged",
                           "Enabling announces open problems that were never sent.", backlog=count)
        request = {"op": "set_enabled", "revision": data["revision"], "enabled": data["enabled"]}
        action = "telegram_enabled" if data["enabled"] else "telegram_disabled"
    reply = call_helper(request, socket_path)
    if reply is None or not reply.get("ok"):
        return _refusal(reply)
    audit = _audit(state_dir, uid, action, now, revision=reply["revision"],
                   changed=bool(reply.get("changed")), enabled=bool(reply.get("enabled")))
    return api(200, credentials=credentials_block(reply), changed=bool(reply.get("changed")), audit=audit)


def _test(state_dir, data, uid, now, socket_path):
    reply = call_helper({"op": "status"}, socket_path)
    if reply is None or not reply.get("ok"):
        return _refusal(reply)
    if not reply["configured"]:
        return failure(409, "not_configured", "No Telegram credentials are saved.")
    if reply["revision"] != data["revision"]:
        return failure(409, "stale_revision",
                       "The credentials changed since this page was loaded; reload it.",
                       revision=reply["revision"])
    status, fields = alert_test_queue.enqueue(state_dir, reply["revision"], uid, now)
    if status == "busy":
        return failure(409, "test_pending", "A test message is already waiting to be sent.")
    if status == "too_soon":
        return failure(429, "test_too_soon", "Wait before requesting another test.",
                       retry_after=fields["retry_after"])
    if status != "queued":
        return failure(503, "state_unavailable", "The test queue cannot be used now.")
    audit = _audit(state_dir, uid, "telegram_test", now, revision=reply["revision"], test_id=fields["id"])
    return api(202, test={"id": fields["id"], "state": "queued", "revision": reply["revision"],
                          "requested_at": fields["created"]}, audit=audit)
