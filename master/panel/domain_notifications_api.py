"""Panel route for per-domain notification preferences (Phase A).
Design: docs/architecture/domain-notifications-backend-plan.md.

    GET  /api/v1/panel/domains/<domain>/notifications
    POST /api/v1/panel/domains/<domain>/notifications
         {request_id, expected_revision, settings}

Served by the authenticated panel process (app.py), like the domain save,
so the audit actor is the session's user and never a field of the body.
Header checks reuse domain_writes (the save's order); this module adds
the path, a smaller body limit, the body parse and the response shape.
A full chat ID is never returned or logged: only its masked form.
The GET's runtime object (B2) comes from the operator API's alerting
status, read through the gateway (alert_status_view.domain_runtime); the
panel never reads the engine's files or settings. A failed read never fails
the GET: its evidence is then "unavailable" or "invalid".
"""

import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import alert_status_view  # noqa: E402
import domain_notifications as store  # noqa: E402
import domain_setup  # noqa: E402
import domain_setup_save  # noqa: E402
import domain_writes  # noqa: E402
from panel_gateway import API_VERSION, Refusal, check_framing, error_body  # noqa: E402

PREFIX = domain_writes.PANEL_PREFIX + "/domains/"
SUFFIX = "/notifications"
MAX_BODY_BYTES = 4096
BODY_KEYS = {"request_id", "expected_revision", "settings"}
READ_ERRORS = {
    "domain_missing": (404, "{domain} is not monitored."),
    "domains_unreadable": (503, "The saved domain configuration cannot be read."),
    "config_unreadable": (503, "The saved notification preferences cannot be read."),
}


def route_domain(route):
    """The path segment naming the domain when route (no query) is a
    notifications route, else None. The segment is checked later."""
    if not route.startswith(PREFIX) or not route.endswith(SUFFIX):
        return None
    segment = route[len(PREFIX):-len(SUFFIX)]
    return segment if segment and "/" not in segment else None


def _domain(target):
    if len(target) > domain_writes.MAX_TARGET_LENGTH:
        raise Refusal(414, "invalid_request", "Request target too long.")
    segment = route_domain(target)
    if segment is None or not domain_setup.DOMAIN_RE.fullmatch(segment):
        raise Refusal(400, "invalid_request",
                      "The path names one saved domain and takes no query parameters.")
    return segment


def check_get(method, target, headers):
    """The domain of an accepted GET, or Refusal."""
    if method != "GET":
        raise Refusal(405, "method_not_allowed",
                      "Notification settings accept GET and POST only.", allow="GET, POST")
    domain = _domain(target)
    check_framing(headers)
    return domain


def check_post(method, target, headers, origins):
    """(domain, body length) of an accepted POST: the save's header rules
    (domain_writes.check_save) on this path, with a 4096-byte limit."""
    domain = _domain(target)
    length = domain_writes.check_save(method, target, headers, origins,
                                      path=PREFIX + domain + SUFFIX)
    if length > MAX_BODY_BYTES:
        raise Refusal(413, "invalid_request", f"Request body over {MAX_BODY_BYTES} bytes.")
    return domain, length


def parse(raw):
    """(settings, request_id, expected_revision), or Refusal(400). Unknown
    keys (actor, token, ...) and duplicate keys are refused; the settings
    themselves are checked by the store (422)."""
    body = domain_writes._envelope(raw, BODY_KEYS,
                                   "request_id, expected_revision and settings")
    request_id, revision = body["request_id"], body["expected_revision"]
    if not isinstance(request_id, str) or not domain_setup_save.REQUEST_ID_RE.fullmatch(request_id):
        raise Refusal(400, "invalid_request", "request_id: 16-64 letters, digits, - or _.")
    if type(revision) is not int or not 0 <= revision <= domain_setup_save.MAX_REVISION:
        raise Refusal(400, "invalid_request", "expected_revision: a whole number from 0 to "
                      f"{domain_setup_save.MAX_REVISION}.")
    return body["settings"], request_id, revision


def describe(domain, entry, alerting=None):
    """The GET body for one domain's saved entry (None: no preferences,
    so today's global domain alerting applies). The chat ID is masked.
    `alerting` is a checked projection (None: unavailable)."""
    alerting = alerting or alert_status_view.unavailable()
    destination = None if entry is None else entry["destination"]
    return {
        "api_version": API_VERSION,
        "domain": domain,
        "revision": 0 if entry is None else entry["revision"],
        "configured": entry is not None,
        "settings": {"mode": "inherit" if entry is None else entry["mode"],
                     "connection": "default" if entry is None else entry["connection"]},
        "destination": {**store.public(destination), "verified": False},
        "destination_configured": destination is not None,
        "capabilities": {"modes": list(store.MODES), "connections": list(store.CONNECTIONS),
                         "destination_actions": list(store.ACTIONS), "delivery_test": False},
        "runtime": alert_status_view.domain_runtime(domain, entry, alerting),
    }


class Notifications:
    """GET and POST for the paths of one DomainWriter (its config_path and
    state_dir); disabled with it."""

    def __init__(self, writer, gateway=None):
        self.enabled = writer.enabled
        self.config_path, self.state_dir = writer.config_path, writer.state_dir
        self.gateway = gateway

    def alerting(self):
        """The alerting projection at this panel's clock (never raises)."""
        if self.gateway is None:
            return alert_status_view.unavailable()
        try:
            alerting = self.gateway.alerting_status()
        except Exception as error:  # noqa: BLE001 - the GET must still answer
            domain_setup_save.log_error(f"panel alerting status raised {type(error).__name__}")
            return alert_status_view.unavailable()
        return alert_status_view.recheck(alerting, time.time())

    def read(self, domain):
        """(status, body)."""
        if not self.enabled:
            return 403, error_body("saving_disabled", "Saving is not enabled on this Master.")
        code, entry = store.view(domain, config_path=self.config_path, state_dir=self.state_dir)
        if code != "ok":
            status, message = READ_ERRORS[code]
            return status, error_body(code, message.format(domain=domain))
        return 200, describe(domain, entry, self.alerting())

    def save(self, domain, raw, username):
        """(status, body, extra headers) for an accepted POST body."""
        if not self.enabled:
            return 403, error_body("saving_disabled", "Saving is not enabled on this Master."), []
        settings, request_id, revision = parse(raw)
        actor = {"user": username, "uid": None, "via": "panel"}
        try:
            result = store.set_preferences(
                settings, domain=domain, config_path=self.config_path, state_dir=self.state_dir,
                actor=actor, request_id=request_id, expected_revision=revision)
        except Exception as error:  # noqa: BLE001 - answered, never a dropped connection
            # The type only: an unexpected message could carry a submitted value.
            domain_setup_save.log_error(f"panel notifications save raised {type(error).__name__}")
            return 500, error_body("notifications_failed", "The save did not finish. Retry with "
                                   "the same request; the Master resolves it safely."), []
        status, body, headers = domain_writes.answer(result)
        if result["code"] == "domain_missing":
            status = 404
        return status, body, headers
