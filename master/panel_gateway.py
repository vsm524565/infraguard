#!/usr/bin/env python3
"""InfraGuard Master panel gateway: bridge from the web layer to the
operator API socket. Reads, plus one POST that saves nothing.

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

Authentication, the web service account and packaging are not part of
this module: handle() must only be called for an authenticated panel
session. Cookies and other browser headers are never sent upstream. The
gateway never changes the socket's permissions; the web layer's account
must be in the infraguard-operator group.
"""

import http.client
import json
import re
import socket
import sys
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

import alert_status_view  # noqa: E402
from domain_bridge import DOMAIN_RE  # noqa: E402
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


def check_preview(method, target, headers, origins):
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
    if target != PREVIEW_PATH:
        raise Refusal(400, "invalid_request", "The preview takes no query parameters.")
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
    if int(value) > MAX_PREVIEW_BYTES:
        raise Refusal(413, "invalid_request", f"Request body over {MAX_PREVIEW_BYTES} bytes.")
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
    if not 200 <= status <= 599 or not _valid_answer(status, body, preview=method == "POST"):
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
        called only for an accepted preview POST, never past its
        Content-Length. A web layer that answers a refused POST without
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
