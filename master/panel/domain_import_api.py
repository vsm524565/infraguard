"""Panel-local inventory import: preview and selected bulk add (aaPanel pilot).
Design: docs/architecture/domain-import.md.

    POST /api/v1/panel/domains/import/preview   {inventory}
    POST /api/v1/panel/domains/import/add       {request_id, inventory, selected}

Served by the authenticated panel process (app.py), like the domain save:
same session, exact Origin, Sec-Fetch-Site and CSRF checks, Content-Length
framing and deadline body reader (domain_writes.check_save with this size).
Both call master/domain_import.py directly. The preview reads the saved
configuration and nothing else; no lookup, probe or dispatcher call. The
audit actor is the signed-in panel user, never a field of the request.
Disabled (no domain_config) exactly as saving is.

Answers: {"api_version": "1", "import": {...}} plus "error" {code, message}
when nothing was added for a reason that is not "unchanged"/"duplicate".
"""

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import domain_import  # noqa: E402
import domain_setup_save  # noqa: E402
from domain_writes import PANEL_PREFIX, _no_duplicates  # noqa: E402
from panel_gateway import API_VERSION, Refusal, error_body  # noqa: E402

PREVIEW_PATH = PANEL_PREFIX + "/domains/import/preview"
ADD_PATH = PANEL_PREFIX + "/domains/import/add"
# the inventory (64 KiB) + up to 100 selected names (253 bytes each) + the envelope
MAX_BODY_BYTES = domain_import.MAX_BYTES + domain_import.MAX_SELECTED * 260 + 2048
PREVIEW_KEYS = {"inventory"}
ADD_KEYS = {"request_id", "inventory", "selected"}
HTTP_STATUS = {"preview": 200, "saved": 200, "duplicate": 200, "unchanged": 200, "pending": 202,
               "invalid": 422, "conflict": 409, "busy": 503, "unavailable": 503}
OK_STATUSES = ("preview", "saved", "duplicate", "unchanged")
BUSY_RETRY_AFTER = "2"
RESULT_KEYS = ("status", "saved", "code", "message", "problems", "items", "revision", "audit",
               "counts", "ignored_hostnames")


def is_route(route):
    return route in (PREVIEW_PATH, ADD_PATH)


def _envelope(raw, keys, names):
    if len(raw) > MAX_BODY_BYTES:
        raise Refusal(413, "invalid_request", f"Request body over {MAX_BODY_BYTES} bytes.")
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Refusal(400, "invalid_request",
                      "The body must be one JSON object without duplicate keys.") from None
    if not isinstance(body, dict) or set(body) != keys:
        raise Refusal(400, "invalid_request", f"The body must have exactly {names}.")
    return body


def parse_preview(raw):
    return _envelope(raw, PREVIEW_KEYS, "inventory")["inventory"]


def parse_add(raw):
    """(inventory, selected, request_id). Selected names and the request ID
    are checked again by domain_import; the shape is checked here."""
    body = _envelope(raw, ADD_KEYS, "request_id, inventory and selected")
    request_id = body["request_id"]
    if not isinstance(request_id, str) or not domain_setup_save.REQUEST_ID_RE.fullmatch(request_id):
        raise Refusal(400, "invalid_request", "request_id: 16-64 letters, digits, - or _.")
    if not isinstance(body["selected"], list):
        raise Refusal(400, "invalid_request", "selected: a list of domain names.")
    return body["inventory"], body["selected"], request_id


def answer(result):
    """(HTTP status, body, extra headers) for a domain_import result."""
    status = HTTP_STATUS[result["status"]]
    body = {"api_version": API_VERSION,
            "import": {key: result[key] for key in RESULT_KEYS if key in result}}
    if result["status"] not in OK_STATUSES:
        code = result.get("code") or result["status"]
        message = result.get("message") or "The import has problems; nothing was added."
        body["error"] = {"code": code, "message": message}
    headers = [("Retry-After", BUSY_RETRY_AFTER)] if result["status"] == "busy" else []
    return status, body, headers


class Importer:
    def __init__(self, writer):
        self.writer = writer

    def _guard(self, work):
        if not self.writer.enabled:
            return 403, error_body("saving_disabled", "Saving is not enabled on this Master."), []
        try:
            return answer(work())
        except Refusal:
            raise
        except Exception as error:  # noqa: BLE001 - answered, never a dropped connection
            domain_setup_save.log_error(f"panel import raised {type(error).__name__}: {error}")
            return 500, error_body("import_failed", "The import did not finish. Retry with the "
                                   "same request; the Master resolves it safely."), []

    def preview(self, raw, username):
        inventory = parse_preview(raw) if self.writer.enabled else None
        return self._guard(lambda: domain_import.preview(inventory, config_path=self.writer.config_path))

    def add(self, raw, username):
        parsed = parse_add(raw) if self.writer.enabled else None
        actor = {"user": username, "uid": None, "via": "panel"}

        def work():
            inventory, selected, request_id = parsed
            return domain_import.bulk_add(inventory, selected, config_path=self.writer.config_path,
                                          state_dir=self.writer.state_dir, actor=actor,
                                          request_id=request_id)
        return self._guard(work)
