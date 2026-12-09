#!/usr/bin/env python3
"""InfraGuard Master panel gateway: bridge from the web layer to the
operator API socket. Reads, a preview, and enrollment session actions.

The browser panel (master/panel/static/operator-client.js and
domain-setup.js) sends same-origin requests. The authenticated web layer
passes each one to PanelGateway.handle(); the gateway checks it
completely, builds the upstream request itself and forwards it over the
operator API's Unix socket (docs/architecture/operator-api.md). Only
these routes exist:

    GET  /api/v1/operator/agents              ?limit=&cursor=
    GET  /api/v1/operator/agents/<agent-id>   ?changes=
    GET  /api/v1/operator/incidents           ?condition=&limit=&cursor=
    GET  /api/v1/operator/incidents/<id>
    GET  /api/v1/operator/domains             ?limit=&cursor=
    GET  /api/v1/operator/domains/<domain>
    GET  /api/v1/operator/alerting/status    (answer checked by alert_status_view)
    POST /api/v1/operator/domains/setup/preview   {wizard draft}
    POST /api/v1/operator/onboarding/sessions
    GET  /api/v1/operator/onboarding/sessions/<session-id>
    POST /api/v1/operator/onboarding/sessions/<session-id>/cancel
    GET  /api/v1/operator/alerting/telegram   (answer rebuilt from allowlisted keys)
    POST /api/v1/operator/alerting/telegram/{credentials,enabled,test,clear}

The preview (docs/architecture/domain-setup-api.md) checks a draft and
saves nothing. Because it is a POST, the gateway accepts it only when the
browser proves it is the panel's own page: an Origin header equal to one
of the configured panel origins (none configured: refused), and
Sec-Fetch-Site, when sent, "same-origin". The body must be
application/json, framed by one Content-Length of at most
MAX_PREVIEW_BYTES; it is read through the web layer's reader only after
every other check passed, and never beyond that length.

Anything else (another method, an action path such as .../close, a body
on a GET, an unknown route or parameter, a malformed ID) is refused here,
before the socket is opened. Upstream answers are passed on with their
status and JSON when they are well-formed API v1 JSON; otherwise, and
when the socket cannot be reached or does not answer in time, the
gateway answers with its own error codes:

    503 upstream_unavailable   the operator socket cannot be reached
    504 upstream_timeout       no complete answer within the timeout
    502 upstream_invalid       the answer is not valid API v1 JSON, or too large

Authentication is provided by the web layer: handle() must only be called
for an authenticated panel session. The web layer checks CSRF before POSTs. Cookies and other browser headers are never sent upstream. The
gateway never changes the socket's permissions; the web layer's account
must be in the infraguard-operator group.
"""

import http.client
import json
import math
from uuid import UUID
import re
import socket
import sys
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

import alert_status_view  # noqa: E402
from domain_bridge import DOMAIN_RE  # noqa: E402
from onboarding_os import os_family  # noqa: E402
from operator_view import valid_agent_id, valid_incident_id  # noqa: E402

API_VERSION = "1"
DEFAULT_SOCKET = "/run/infraguard-operator/operator.sock"
PREFIX = "/api/v1/operator"

MAX_TARGET_LENGTH = 2048            # the operator API's own limit
MAX_RESPONSE_BYTES = 1024 * 1024    # a domain detail is tens of KiB
UPSTREAM_TIMEOUT = 15.0             # whole exchange; the API itself allows 10 s
MAX_UPSTREAM_HEADERS = 32

PREVIEW_PATH = PREFIX + "/domains/setup/preview"
MAX_PREVIEW_BYTES = 16384           # domain_setup.MAX_DRAFT_BYTES
PREVIEW_TIMEOUT = 25.0              # the preview itself allows 15 s, plus a queued read
PREVIEW_STEPS = ("domain", "schedules", "notifications", "review")
JSON_MEDIA = "application/json"
ALERTING_PATH = PREFIX + "/alerting/status"
ONBOARDING_PATH = PREFIX + "/onboarding/sessions"
MAX_ONBOARDING_BYTES = 1024
TELEGRAM_PATH = PREFIX + "/alerting/telegram"
TELEGRAM_KINDS = ("credentials", "enabled", "test", "clear")
MAX_TELEGRAM_BYTES = 2048
RUNTIME_TIMEOUT = 3.0               # the panel's own read of the alerting status

# Query parameters per route, in the order they are sent upstream.
QUERY_KEYS = {
    "agents": ("limit", "cursor"),
    "agent": ("changes",),
    "incidents": ("condition", "limit", "cursor"),
    "incident": (),
    "domains": ("limit", "cursor"),
    "domain": (),
    "alerting": (),
}
# Values the gateway accepts. Ranges (limit 1-500 and so on) are left to
# the operator API, whose 400 answer is passed on unchanged. A cursor is
# opaque: any unpadded base64url text is forwarded byte for byte.
VALUE_RE = {
    "limit": re.compile(r"[0-9]{1,6}"),
    "changes": re.compile(r"[0-9]{1,6}"),
    "condition": re.compile(r"active|recovered|all"),
    "cursor": re.compile(r"[A-Za-z0-9_-]{1,1024}"),
}
ID_CHECKS = {
    "agents": valid_agent_id,
    "incidents": valid_incident_id,
    "domains": lambda value: bool(DOMAIN_RE.fullmatch(value)),
}
ID_ROUTES = {"agents": "agent", "incidents": "incident", "domains": "domain"}
ID_NAMES = {"agents": "Agent ID", "incidents": "Incident ID", "domains": "Domain"}


class Refusal(Exception):
    """A request the gateway answers itself, without connecting."""

    def __init__(self, status, code, message, allow="GET"):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.allow = allow


def error_body(code, message):
    return {"api_version": API_VERSION, "error": {"code": code, "message": message}}


# ----------------------------------------------------------------------
# Request checks (no I/O)
# ----------------------------------------------------------------------

def check_framing(headers):
    """Refuse any request body. `headers` maps lowercase names to a list
    of values. A GET may carry Content-Length: 0 and nothing else."""
    if headers.get("transfer-encoding"):
        raise Refusal(400, "invalid_request", "Request bodies are not accepted.")
    lengths = headers.get("content-length") or []
    if len(lengths) > 1:
        raise Refusal(400, "invalid_request", "Content-Length must be given once.")
    if lengths and lengths[0].strip() != "0":
        raise Refusal(400, "invalid_request", "Request bodies are not accepted.")


def parse_query(raw, allowed):
    """{key: value} from a raw query string, strictly: every pair has a
    value, keys are known and given once, values match VALUE_RE."""
    params = {}
    if raw == "":
        return params
    for pair in raw.split("&"):
        key, sep, value = pair.partition("=")
        if not sep:
            raise Refusal(400, "invalid_request", "Query string is not valid.")
        try:
            key = unquote(key, errors="strict")
            value = unquote(value, errors="strict")
        except UnicodeDecodeError:
            raise Refusal(400, "invalid_request", "Query string is not valid.") from None
        if key not in allowed:
            raise Refusal(400, "invalid_request", f"Unknown parameter: {key[:40]}.")
        if key in params:
            raise Refusal(400, "invalid_request", "Each parameter may be given once.")
        if not VALUE_RE[key].fullmatch(value):
            raise Refusal(400, "invalid_request", f"{key} is not valid.")
        params[key] = value
    return params


def upstream_target(method, target, headers):
    """The operator API request target for an accepted panel request.
    Raises Refusal for anything the gateway does not forward."""
    if method != "GET":
        raise Refusal(405, "method_not_allowed",
                      "Only GET, and POST to the domain setup preview, are accepted.")
    check_framing(headers)
    if len(target) > MAX_TARGET_LENGTH:
        raise Refusal(414, "invalid_request", "Request target too long.")
    if not target.startswith("/") or target.startswith("//") or "#" in target:
        raise Refusal(400, "invalid_request", "Request target is not valid.")
    if any(ord(c) < 0x21 or ord(c) > 0x7e for c in target):
        raise Refusal(400, "invalid_request", "Request target is not valid.")

    parts = urlsplit(target)
    if not parts.path.startswith(PREFIX + "/"):
        raise Refusal(404, "not_found", "No such operator endpoint.")
    segments = parts.path[len(PREFIX) + 1:].split("/")

    if len(segments) == 3 and segments[:2] == ["onboarding", "sessions"]:
        if not valid_session_id(segments[2]):
            raise Refusal(404, "unknown_session", "Session not found.")
        if parts.query:
            raise Refusal(400, "invalid_request", "This endpoint takes no query parameters.")
        return ONBOARDING_PATH + "/" + segments[2]
    if segments == ["alerting", "telegram"]:
        if parts.query:
            raise Refusal(400, "invalid_request", "This endpoint takes no query parameters.")
        return TELEGRAM_PATH
    if segments == ["alerting", "status"]:
        route, path = "alerting", ALERTING_PATH
    elif len(segments) == 1 and segments[0] in ID_ROUTES:
        route, path = segments[0], f"{PREFIX}/{segments[0]}"
    elif len(segments) == 2 and segments[0] in ID_ROUTES:
        collection, item = segments
        if item == "":                       # a trailing slash: not a route
            raise Refusal(404, "not_found", "No such operator endpoint.")
        # Raw segment, never percent-decoded: every valid ID is plain ASCII.
        if not ID_CHECKS[collection](item):
            raise Refusal(400, "invalid_request", f"{ID_NAMES[collection]} is not valid.")
        route, path = ID_ROUTES[collection], f"{PREFIX}/{collection}/{item}"
    else:
        # Includes action paths (/incidents/<id>/close) and trailing slashes.
        raise Refusal(404, "not_found", "No such operator endpoint.")

    params = parse_query(parts.query, QUERY_KEYS[route])
    query = "&".join(f"{key}={quote(params[key], safe='')}"
                     for key in QUERY_KEYS[route] if key in params)
    return path + ("?" + query if query else "")


def valid_session_id(value):
    try:
        parsed = UUID(value)
        return str(parsed) == value and parsed.version == 4
    except (ValueError, TypeError, AttributeError):
        return False


def onboarding_route(target):
    """Return create/get/cancel for exactly the onboarding route family."""
    path = target.split("#", 1)[0].split("?", 1)[0]
    if path == ONBOARDING_PATH:
        return "create"
    if not path.startswith(ONBOARDING_PATH + "/"):
        return None
    parts = path[len(ONBOARDING_PATH) + 1:].split("/")
    if len(parts) == 1:
        return "get"
    if len(parts) == 2 and parts[1] == "cancel":
        return "cancel"
    return None


def telegram_route(target):
    """"get", one of TELEGRAM_KINDS, or None for exactly the Telegram
    settings routes."""
    path = target.split("#", 1)[0].split("?", 1)[0]
    if path == TELEGRAM_PATH:
        return "get"
    if path.startswith(TELEGRAM_PATH + "/"):
        kind = path[len(TELEGRAM_PATH) + 1:]
        if kind in TELEGRAM_KINDS:
            return kind
    return None


def is_preview(target):
    """True when the request is meant for the setup preview, with or
    without a query string, so that its own refusals apply."""
    return target.split("#", 1)[0].split("?", 1)[0] == PREVIEW_PATH


def json_media(values):
    """One Content-Type of application/json, optionally ; charset=utf-8:
    the operator API's own rule."""
    if len(values) != 1:
        return False
    media, _, params = values[0].partition(";")
    return media.strip().lower() == JSON_MEDIA and params.strip().lower() in ("", "charset=utf-8")


def check_preview(method, target, headers, origins, path=PREVIEW_PATH, limit=MAX_PREVIEW_BYTES):
    """Body length of an accepted preview request. Raises Refusal, without
    reading anything, for any other request to the preview path.

    Cross-site request forgery: a browser sends Origin on every POST and
    cannot be made to forge it, so only the configured panel origins are
    accepted, compared exactly. Sec-Fetch-Site, sent by current browsers,
    must then say same-origin. An application/json body also cannot be
    sent cross-origin without a CORS preflight, which the gateway never
    grants (OPTIONS is refused)."""
    if method != "POST":
        raise Refusal(405, "method_not_allowed", "The domain setup preview accepts POST only.",
                      allow="POST")
    if len(target) > MAX_TARGET_LENGTH:
        raise Refusal(414, "invalid_request", "Request target too long.")
    if target != path:
        raise Refusal(400, "invalid_request", "This endpoint takes no query parameters.")
    origin = headers.get("origin") or []
    if len(origin) != 1 or origin[0] not in origins:
        raise Refusal(403, "forbidden", "The request did not come from the panel.")
    site = headers.get("sec-fetch-site")
    if site is not None and site != ["same-origin"]:
        raise Refusal(403, "forbidden", "The request did not come from the panel.")
    if headers.get("transfer-encoding") is not None:
        raise Refusal(400, "invalid_request", "Transfer-Encoding is not supported; send Content-Length.")
    lengths = headers.get("content-length")
    if not lengths:
        raise Refusal(400, "invalid_request", "Content-Length is required.")
    if len(lengths) != 1:
        raise Refusal(400, "invalid_request", "Content-Length must be given once.")
    value = lengths[0].strip()
    if not value.isascii() or not value.isdigit() or len(value) > 9:
        raise Refusal(400, "invalid_request", "Content-Length is not a whole number.")
    if int(value) > limit:
        raise Refusal(413, "invalid_request", f"Request body over {limit} bytes.")
    if not json_media(headers.get("content-type") or []):
        raise Refusal(415, "unsupported_media_type", "Send the body as application/json.")
    return int(value)


def read_request_body(reader, length):
    """Exactly `length` bytes from reader(n), never asking for more than is
    still due. The web layer's socket timeout bounds each call."""
    chunks, remaining = [], length
    while remaining:
        try:
            chunk = reader(remaining) if reader is not None else b""
        except (OSError, ValueError):
            chunk = b""
        if not chunk:
            raise Refusal(400, "invalid_request", "The request body ended early.")
        chunk = bytes(chunk[:remaining])
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


# ----------------------------------------------------------------------
# Upstream exchange
# ----------------------------------------------------------------------

class _Timeout(Exception):
    pass


def _read_body(response, deadline, sock):
    """At most MAX_RESPONSE_BYTES + 1 bytes, within the deadline."""
    length = response.getheader("Content-Length")
    if length is not None:
        if not length.isascii() or not length.isdigit() or len(length) > 9:
            raise ValueError("invalid Content-Length")
        if int(length) > MAX_RESPONSE_BYTES:
            raise OverflowError
    chunks, total = [], 0
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise _Timeout
        sock.settimeout(left)
        chunk = response.read1(min(65536, MAX_RESPONSE_BYTES + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise OverflowError
    if length is not None and total != int(length):
        raise ValueError("answer shorter than its Content-Length")
    return b"".join(chunks)


def _valid_preview(body):
    """The preview result keys the panel renders, in their documented types."""
    errors = body.get("errors")
    return (isinstance(body.get("valid"), bool)
            and isinstance(errors, dict) and sorted(errors) == sorted(PREVIEW_STEPS)
            and all(isinstance(messages, list) and all(isinstance(m, str) for m in messages)
                    for messages in errors.values())
            and isinstance(body.get("next_runs"), dict)
            and all(isinstance(body.get(key), (dict, type(None)))
                    for key in ("config", "target", "notifications")))


def _valid_answer(status, body, preview=False):
    if not isinstance(body, dict) or body.get("api_version") != API_VERSION:
        return False
    if status == 200:
        return "error" not in body and (not preview or _valid_preview(body))
    failure = body.get("error")
    return (isinstance(failure, dict) and isinstance(failure.get("code"), str)
            and isinstance(failure.get("message"), str))


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _install(value):
    keys = {"command", "package_url", "agent_version", "archive_sha256", "bootstrap_sha256",
            "endpoint", "ca_file", "master_pin_sha256", "side_effects"}
    if not isinstance(value, dict) or set(value) != keys:
        return False
    strings = keys - {"side_effects"}
    return (all(isinstance(value[k], str) and 0 < len(value[k]) <= 8192 for k in strings)
            and re.fullmatch(r"[0-9a-f]{64}", value["archive_sha256"]) is not None
            and re.fullmatch(r"[0-9a-f]{64}", value["bootstrap_sha256"]) is not None
            and isinstance(value["side_effects"], list) and len(value["side_effects"]) <= 10
            and all(isinstance(x, str) and len(x) <= 512 for x in value["side_effects"]))


def _onboarding_answer(status, body, kind):
    """Validate exact onboarding shapes; never forward unexpected fields."""
    if not isinstance(body, dict) or body.get("api_version") != API_VERSION:
        return None
    if status >= 400:
        err = body.get("error")
        if not isinstance(err, dict) or not isinstance(err.get("code"), str):
            return None
        code = err["code"]
        if code not in {"invalid_request", "unsupported_media_type", "session_active", "session_claimed",
                        "unknown_session", "too_many_sessions", "state_unavailable", "onboarding_not_configured",
                        "forbidden", "audit_incomplete", "not_found", "method_not_allowed"}:
            return None
        clean = {"code": code, "message": "The onboarding request could not be completed."}
        if "session_id" in err:
            if not valid_session_id(err["session_id"]) or not _number(err.get("expires_at")):
                return None
            clean.update(session_id=err["session_id"], expires_at=err["expires_at"])
        return {"api_version": API_VERSION, "error": clean}
    if kind == "create":
        keys = {"api_version", "session_id", "token", "expires_at", "install"}
        if (status != 201 or set(body) != keys or not valid_session_id(body["session_id"])
                or not isinstance(body["token"], str) or not re.fullmatch(r"[0-9a-f]{64}", body["token"])
                or not _number(body["expires_at"]) or not _install(body["install"])
                or body["token"] in json.dumps(body["install"])):
            return None
        return body
    if kind == "cancel":
        if (status != 200 or set(body) != {"api_version", "session_id", "state"}
                or not valid_session_id(body["session_id"]) or body["state"] not in
                ("cancelled", "expired", "replaced", "failed")):
            return None
        return body
    keys = {"api_version", "session_id", "state", "expires_at", "os", "time_sync", "install",
            "claim", "enrolled_at", "first_heartbeat_at", "liveness", "failure"}
    if status != 200 or set(body) != keys or not valid_session_id(body["session_id"]):
        return None
    family = os_family(body["os"])
    if (body["state"] not in ("issued", "claimed", "enrolled", "reporting", "expired", "cancelled", "replaced", "failed")
            or not _number(body["expires_at"]) or (body["install"] is not None and not _install(body["install"]))
            or (body["os"] is not None and family is None)
            or body["time_sync"] not in ("chrony", "existing", None)
            or (body["enrolled_at"] is not None and not _number(body["enrolled_at"]))
            or (body["first_heartbeat_at"] is not None and not isinstance(body["first_heartbeat_at"], str))
            or body["liveness"] not in ("online", "stale", "offline", "never_seen", "unknown", None)):
        return None
    claim = body["claim"]
    if claim is not None and (not isinstance(claim, dict) or set(claim) != {"agent_id", "hostname", "key_fingerprint", "claimed_at"}
            or not valid_session_id(claim["agent_id"]) or not isinstance(claim["hostname"], str)
            or len(claim["hostname"]) > 1024 or not isinstance(claim["key_fingerprint"], str)
            or re.fullmatch(r"[0-9a-f]{16}", claim["key_fingerprint"]) is None or not _number(claim["claimed_at"])):
        return None
    failure = body["failure"]
    if failure is not None and (not isinstance(failure, dict) or set(failure) != {"code", "at"}
            or not isinstance(failure["code"], str) or not re.fullmatch(r"[a-z_]{1,64}", failure["code"])
            or not _number(failure["at"])):
        return None
    return {**body, "os": family}


TELEGRAM_ERROR_CODES = {
    "invalid_request", "unsupported_media_type", "stale_revision", "not_configured",
    "backlog_unacknowledged", "test_pending", "test_too_soon", "state_unavailable", "busy",
    "helper_unavailable", "config_unavailable", "forbidden", "not_found", "method_not_allowed",
}
TELEGRAM_TEST_STATES = ("queued", "sent", "failed", "expired", "superseded")


def _int(value, null=False):
    return (null and value is None) or (type(value) is int and 0 <= value <= 999999999)


def _telegram_credentials(value):
    if (not isinstance(value, dict) or set(value) != {"state", "revision", "enabled", "masked"}
            or value["state"] not in ("configured", "unset", "unavailable")
            or not _int(value["revision"], null=True)
            or not (value["enabled"] is None or isinstance(value["enabled"], bool))
            or not (value["masked"] is None
                    or (isinstance(value["masked"], str) and re.fullmatch(r"\*\*\*(?:[0-9]{4})?", value["masked"])))):
        return None
    return {key: value[key] for key in ("state", "revision", "enabled", "masked")}


def _telegram_test(value, queued=False):
    keys = {"id", "state", "revision", "requested_at"} if queued else \
        {"id", "state", "code", "revision", "requested_at", "finished_at"}
    if (not isinstance(value, dict) or set(value) != keys
            or not isinstance(value["id"], str) or not re.fullmatch(r"[0-9a-f]{32}", value["id"])
            or value["state"] not in TELEGRAM_TEST_STATES or not _int(value["revision"])
            or not _number(value["requested_at"])):
        return None
    if not queued and (not (value["code"] is None or (isinstance(value["code"], str)
                            and re.fullmatch(r"[a-z_]{1,32}", value["code"])))
                       or not (value["finished_at"] is None or _number(value["finished_at"]))):
        return None
    return {key: value[key] for key in keys}


def _telegram_answer(status, body, kind):
    """The answer rebuilt from allowlisted, validated fields, or None.
    No free text from upstream is passed on, so a token can never leak."""
    if not isinstance(body, dict) or body.get("api_version") != API_VERSION:
        return None
    if status >= 400:
        err = body.get("error")
        if not isinstance(err, dict) or err.get("code") not in TELEGRAM_ERROR_CODES:
            return None
        clean = {"code": err["code"], "message": "The Telegram settings request could not be completed."}
        extra = {field: body[field] for field in ("revision", "backlog", "retry_after") if field in body}
        if any(not _int(value) for value in extra.values()):
            return None
        return {"api_version": API_VERSION, "error": clean, **extra}
    if kind == "get":
        telegram = body.get("telegram")
        if status != 200 or set(body) != {"api_version", "telegram"} or not isinstance(telegram, dict) \
                or set(telegram) != {"credentials", "test"}:
            return None
        credentials = _telegram_credentials(telegram["credentials"])
        test = None if telegram["test"] is None else _telegram_test(telegram["test"])
        if credentials is None or (telegram["test"] is not None and test is None):
            return None
        return {"api_version": API_VERSION, "telegram": {"credentials": credentials, "test": test}}
    if kind == "test":
        if status != 202 or set(body) != {"api_version", "test", "audit"} \
                or body["audit"] not in ("recorded", "incomplete"):
            return None
        test = _telegram_test(body["test"], queued=True)
        return None if test is None else {"api_version": API_VERSION, "test": test, "audit": body["audit"]}
    if (status != 200 or set(body) != {"api_version", "credentials", "changed", "audit"}
            or body["audit"] not in ("recorded", "incomplete") or not isinstance(body["changed"], bool)):
        return None
    credentials = _telegram_credentials(body["credentials"])
    return None if credentials is None else {"api_version": API_VERSION, "credentials": credentials,
                                             "changed": body["changed"], "audit": body["audit"]}


def forward(socket_path, target, timeout=UPSTREAM_TIMEOUT, body=None):
    """(status, body) from the operator API for an already checked target:
    a GET, or with `body` (bytes) a POST of application/json. The gateway
    owns the socket for the whole exchange, so every receive waits no
    longer than what is left of `timeout`."""
    return exchange(socket_path, target, timeout, body)[:2]


def exchange(socket_path, target, timeout=UPSTREAM_TIMEOUT, body=None):
    """forward() plus why: "answer" (the operator API's, any status),
    "unavailable" (no connection, timeout, connection lost) or "invalid"
    (the answer is not valid HTTP, API v1 JSON or, for the alerting
    status, a valid projection; or it is too large)."""
    unavailable = "unavailable"
    deadline = time.monotonic() + timeout
    method = "GET" if body is None else "POST"
    framing = ("" if body is None else
               f"Content-Type: {JSON_MEDIA}\r\nContent-Length: {len(body)}\r\n")
    request = (f"{method} {target} HTTP/1.1\r\nHost: localhost\r\n"
               f"Accept: application/json\r\n{framing}Connection: close\r\n\r\n").encode("ascii")
    request += body or b""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        try:
            sock.settimeout(timeout)
            sock.connect(socket_path)
            sock.sendall(request)
        except (socket.timeout, TimeoutError):
            return (504, error_body("upstream_timeout", "The operator API did not answer in time."),
                    unavailable)
        except OSError:
            return (503, error_body("upstream_unavailable", "The operator API cannot be reached."),
                    unavailable)

        try:
            sock.settimeout(max(0.001, deadline - time.monotonic()))
            response = http.client.HTTPResponse(sock, method=method)
            response.begin()
            if len(response.headers) > MAX_UPSTREAM_HEADERS:
                raise ValueError("too many headers")
            raw = _read_body(response, deadline, sock)
        except (socket.timeout, TimeoutError, _Timeout):
            return (504, error_body("upstream_timeout", "The operator API did not answer in time."),
                    unavailable)
        except OverflowError:
            return 502, error_body("upstream_invalid", "The operator API answer is too large."), \
                "invalid"
        except (OSError, http.client.HTTPException, ValueError) as failure:
            # The HTTP answer is unchanged; the cause decides the kind
            # (a connection lost mid-answer is not an invalid payload).
            kind = unavailable if isinstance(failure, OSError) else "invalid"
            return 502, error_body("upstream_invalid", "The operator API answer is not valid."), kind
    finally:
        sock.close()

    status = response.status
    content_type = (response.getheader("Content-Type") or "").split(";")[0].strip().lower()
    try:
        body = json.loads(raw.decode("utf-8")) if content_type == "application/json" else None
    except (UnicodeDecodeError, ValueError):
        body = None
    # The only POST forwarded is the preview, so its answer has its shape.
    invalid = (502, error_body("upstream_invalid", "The operator API answer is not valid."),
               "invalid")
    kind = onboarding_route(target)
    if kind:
        try:
            body = _onboarding_answer(status, body, kind)
        except (TypeError, ValueError, KeyError):
            body = None
        if not 200 <= status <= 599 or body is None:
            return invalid
        if status < 400 and kind in ("get", "cancel"):
            expected_id = target[len(ONBOARDING_PATH) + 1:].split("/", 1)[0]
            if body.get("session_id") != expected_id:
                return invalid
    elif telegram_route(target):
        try:
            body = _telegram_answer(status, body, telegram_route(target))
        except (TypeError, ValueError, KeyError):
            body = None
        if not 200 <= status <= 599 or body is None:
            return invalid
    elif not 200 <= status <= 599 or not _valid_answer(status, body, preview=method == "POST"):
        return invalid
    if status == 200 and target == ALERTING_PATH:
        try:
            body = alert_status_view.check_answer(body)   # rebuilt: allowlisted keys only
        except alert_status_view.Invalid:
            return invalid
    return status, body, "answer"


# ----------------------------------------------------------------------
# Entry point for the web layer
# ----------------------------------------------------------------------

class PanelGateway:
    """Call handle() from the authenticated same-origin web layer.

    `origins` lists the panel's own origins exactly as browsers send them
    (scheme://host[:port], e.g. "https://master.example:8443"). Without
    one, the preview POST is refused; reads do not need it."""

    def __init__(self, socket_path=DEFAULT_SOCKET, timeout=UPSTREAM_TIMEOUT,
                 origins=(), preview_timeout=PREVIEW_TIMEOUT):
        self.socket_path = str(socket_path)
        self.timeout = timeout
        self.origins = frozenset(origins)
        self.preview_timeout = preview_timeout

    def alerting_status(self, timeout=None):
        """The panel's own read of the alerting status: a checked
        "alerting" projection, or alert_status_view.unavailable() with
        evidence "invalid" (a bad payload) or "unavailable" (timeout,
        connection failure, or an operator error answer)."""
        status, body, kind = exchange(self.socket_path, ALERTING_PATH,
                                      RUNTIME_TIMEOUT if timeout is None else timeout)
        if kind == "answer" and status == 200:
            return body["alerting"]
        return alert_status_view.unavailable("invalid" if kind == "invalid" else "unavailable")

    def _exchange(self, method, target, headers, read_body):
        """(status, body, Allow value for a 405)."""
        try:
            kind = onboarding_route(target)
            if kind in ("create", "cancel"):
                if "#" in target:
                    raise Refusal(400, "invalid_request", "Request target is not valid.")
                path = target.split("?", 1)[0]
                if kind == "create":
                    path = ONBOARDING_PATH
                elif not valid_session_id(path[len(ONBOARDING_PATH) + 1:-len("/cancel")]):
                    raise Refusal(404, "unknown_session", "Session not found.")
                length = check_preview(method, target, headers, self.origins, path=path, limit=MAX_ONBOARDING_BYTES)
                body = read_request_body(read_body, length)
                return (*forward(self.socket_path, path, self.timeout, body=body), None)
            tkind = telegram_route(target)
            if tkind in TELEGRAM_KINDS:
                path = target.split("?", 1)[0]
                length = check_preview(method, target, headers, self.origins, path=path,
                                       limit=MAX_TELEGRAM_BYTES)
                body = read_request_body(read_body, length)
                return (*forward(self.socket_path, path, self.timeout, body=body), None)
            if is_preview(target):
                length = check_preview(method, target, headers, self.origins)
                body = read_request_body(read_body, length)
                return (*forward(self.socket_path, PREVIEW_PATH, self.preview_timeout,
                                 body=body), None)
            return (*forward(self.socket_path, upstream_target(method, target, headers),
                             self.timeout), None)
        except Refusal as refusal:
            return refusal.status, error_body(refusal.code, refusal.message), refusal.allow

    def handle(self, method, target, headers=None, read_body=None):
        """(status, response headers, body bytes) for one panel request.
        `headers` is a list of (name, value) pairs as received.
        `read_body(n)` returns up to n bytes of the request body; it is
        called only for an accepted POST, never past its Content-Length. A web layer that answers a refused POST without
        reading its body should close the connection."""
        grouped = {}
        for name, value in headers or ():
            grouped.setdefault(name.lower(), []).append(value)
        status, body, allow = self._exchange(method, target, grouped, read_body)
        data = (json.dumps(body, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
        response_headers = [
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(data))),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
        ]
        if status == 405:
            response_headers.append(("Allow", allow or "GET"))
        return status, response_headers, data
