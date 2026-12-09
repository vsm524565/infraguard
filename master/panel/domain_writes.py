"""Panel-local domain setup Save and the configured-domains read.
Design: docs/architecture/panel-domain-save.md.

    GET  /api/v1/panel/domains/setup/state   revision + configured domain names
    POST /api/v1/panel/domains/setup/save    {request_id, expected_revision, draft}
    GET  /api/v1/panel/domains/setup/entry/<domain>   one saved entry, for editing
    POST /api/v1/panel/domains/setup/update  {request_id, expected_revision, domain, draft}

These routes are served by the authenticated panel process itself (app.py),
not forwarded to the operator socket: the save calls
domain_setup_save.save() (and the edit domain_setup_update.update()) directly so that the audit actor is the signed-in
panel user (from the server-side session), never a field of the request.
The preview stays on the operator socket.

Saving is off unless the panel configuration names both trusted absolute
paths (domain_config, domain_state_dir). Every check here works on headers
and the target only; the body is read by the caller through its deadline
reader only after check_save() passed, and never beyond Content-Length.
"""

import json
import os
import stat
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import domain_setup  # noqa: E402
import domain_setup_save  # noqa: E402
import domain_setup_update  # noqa: E402
from panel_gateway import (  # noqa: E402
    API_VERSION, Refusal, check_framing, error_body, json_media)

PANEL_PREFIX = "/api/v1/panel"
SAVE_PATH = PANEL_PREFIX + "/domains/setup/save"
STATE_PATH = PANEL_PREFIX + "/domains/setup/state"
ENTRY_PREFIX = PANEL_PREFIX + "/domains/setup/entry/"
UPDATE_PATH = PANEL_PREFIX + "/domains/setup/update"
ENVELOPE_KEYS = {"request_id", "expected_revision", "draft"}
UPDATE_KEYS = ENVELOPE_KEYS | {"domain"}
# The draft itself is limited to domain_setup.MAX_DRAFT_BYTES (as for the
# preview); the envelope adds a request ID and a revision.
MAX_SAVE_BYTES = domain_setup.MAX_DRAFT_BYTES + 1024
MAX_TARGET_LENGTH = 2048
MAX_LISTED_DOMAINS = 500     # the dispatcher allows 20; a hand-edited file is bounded too
BUSY_RETRY_AFTER = "2"

# domain_setup_save statuses -> HTTP status, and the error code for
# statuses that have none of their own.
HTTP_STATUS = {"saved": 200, "duplicate": 200, "pending": 202, "invalid": 422,
               "conflict": 409, "busy": 503, "unavailable": 503}
RESULT_KEYS = ("status", "saved", "code", "message", "errors", "domain", "revision",
               "current_revision", "audit")


def is_panel_route(path):
    return path == PANEL_PREFIX or path.startswith(PANEL_PREFIX + "/")


def check_paths(config_path, state_dir):
    """(config_path, state_dir) as given, both None, or ValueError. Both
    must be given together, as absolute, normalized paths: saving is an
    explicit opt-in and nothing is derived or defaulted."""
    if config_path is None and state_dir is None:
        return None, None
    if config_path is None or state_dir is None:
        raise ValueError("domain_config and domain_state_dir must be given together")
    for name, value in (("domain_config", config_path), ("domain_state_dir", state_dir)):
        # normpath keeps a leading "//", so it is refused separately.
        if not isinstance(value, str) or not value.startswith("/") or value.startswith("//") \
                or "\0" in value \
                or os.path.normpath(value) != value or value == "/":
            raise ValueError(f"{name} must be an absolute, normalized path")
    if Path(state_dir) == Path(config_path) or Path(state_dir) in Path(config_path).parents:
        raise ValueError("domain_config must not be inside domain_state_dir")
    return config_path, state_dir


def _directory(path, name):
    try:
        info = os.lstat(path)
    except OSError as error:
        raise ValueError(f"{name} {path}: {error.strerror}") from None
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"{name} {path}: not a directory (symbolic links are refused)")


# ----------------------------------------------------------------------
# Request checks (headers and target only; no body is read)
# ----------------------------------------------------------------------

def check_state(method, target, headers):
    if method != "GET":
        raise Refusal(405, "method_not_allowed", "The domain setup state accepts GET only.")
    if target != STATE_PATH:
        raise Refusal(400, "invalid_request", "The domain setup state takes no query parameters.")
    check_framing(headers)


def check_entry(method, target, headers):
    """The domain named by an entry read target, or Refusal."""
    if method != "GET":
        raise Refusal(405, "method_not_allowed", "The saved domain entry accepts GET only.",
                      allow="GET")
    if len(target) > MAX_TARGET_LENGTH:
        raise Refusal(414, "invalid_request", "Request target too long.")
    domain = target[len(ENTRY_PREFIX):] if target.startswith(ENTRY_PREFIX) else ""
    if not domain_setup.DOMAIN_RE.fullmatch(domain):
        raise Refusal(400, "invalid_request",
                      "The entry path names one saved domain and takes no query parameters.")
    check_framing(headers)
    return domain


def check_save(method, target, headers, origins, path=SAVE_PATH, limit=MAX_SAVE_BYTES):
    """Body length of an accepted save (or update, by path) request; the
    same rules as the preview (panel_gateway.check_preview) with this path
    and size."""
    if method != "POST":
        raise Refusal(405, "method_not_allowed", "The domain setup save accepts POST only.",
                      allow="POST")
    if len(target) > MAX_TARGET_LENGTH:
        raise Refusal(414, "invalid_request", "Request target too long.")
    if target != path:
        raise Refusal(400, "invalid_request", "The save takes no query parameters.")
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


def _no_duplicates(pairs):
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError(f"duplicate key {key[:40]!r}")
        seen[key] = value
    return seen


def parse_save(raw):
    """(draft, request_id, expected_revision) from the body bytes, or
    Refusal(400). Unknown keys, including any actor, are refused."""
    body = _envelope(raw, ENVELOPE_KEYS, "request_id, expected_revision and draft")
    return _common(body)


def parse_update(raw):
    """(draft, request_id, expected_revision, domain), as parse_save."""
    body = _envelope(raw, UPDATE_KEYS, "request_id, expected_revision, domain and draft")
    domain = body["domain"]
    if not isinstance(domain, str) or not domain_setup.DOMAIN_RE.fullmatch(domain):
        raise Refusal(400, "invalid_request", "domain: the saved domain name, such as example.com.")
    return (*_common(body), domain)


def _envelope(raw, keys, names):
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Refusal(400, "invalid_request",
                      "The body must be one JSON object without duplicate keys.") from None
    if not isinstance(body, dict) or set(body) != keys:
        raise Refusal(400, "invalid_request", f"The body must have exactly {names}.")
    return body


def _common(body):
    request_id, revision, draft = body["request_id"], body["expected_revision"], body["draft"]
    if not isinstance(request_id, str) or not domain_setup_save.REQUEST_ID_RE.fullmatch(request_id):
        raise Refusal(400, "invalid_request", "request_id: 16-64 letters, digits, - or _.")
    if type(revision) is not int or not 0 <= revision <= domain_setup_save.MAX_REVISION:
        raise Refusal(400, "invalid_request",
                      f"expected_revision: a whole number from 0 to {domain_setup_save.MAX_REVISION}.")
    if not isinstance(draft, dict):
        raise Refusal(400, "invalid_request", "draft: must be a JSON object.")
    return draft, request_id, revision


# ----------------------------------------------------------------------
# Operations
# ----------------------------------------------------------------------

class DomainWriter:
    """Save and state for one trusted configuration file and state
    directory. Disabled (both None) answers state with saving: false and
    refuses every save."""

    def __init__(self, config_path=None, state_dir=None):
        config_path, state_dir = check_paths(config_path, state_dir)
        self.enabled = config_path is not None
        self.config_path = Path(config_path) if self.enabled else None
        self.state_dir = Path(state_dir) if self.enabled else None
        if self.enabled:
            _directory(self.state_dir, "domain_state_dir")
            _directory(self.config_path.parent, "domain_config directory")

    def state(self):
        """(status, body): the revision and configured domain names, never
        the raw configuration."""
        if not self.enabled:
            return 200, {"api_version": API_VERSION, "saving": False, "revision": None,
                         "domains": []}
        try:
            # Bounded, regular-file, no-symlink read shared with the save.
            data = domain_setup_save._read_config(self.config_path)
        except OSError:
            return 503, error_body("config_unreadable", "The saved domain configuration cannot be read.")
        revision, names = 0, []
        if data is not None:
            try:
                config = json.loads(data)
            except (UnicodeDecodeError, ValueError, RecursionError):
                config = None
            if not isinstance(config, dict) or not isinstance(config.get("domains"), list) \
                    or type(config.get("revision", 0)) is not int:
                return 503, error_body("config_unreadable",
                                       "The saved domain configuration cannot be read.")
            revision = config.get("revision", 0)
            names = sorted({entry["domain"] for entry in config["domains"]
                            if isinstance(entry, dict) and isinstance(entry.get("domain"), str)
                            and domain_setup.DOMAIN_RE.fullmatch(entry["domain"])})
        return 200, {"api_version": API_VERSION, "saving": True, "revision": revision,
                     "domains": names[:MAX_LISTED_DOMAINS]}

    def save(self, raw, username):
        """(status, body, extra headers) for an accepted body. The actor is
        built here from the authenticated session's user name."""
        if not self.enabled:
            return 403, error_body("saving_disabled", "Saving is not enabled on this Master."), []
        draft, request_id, revision = parse_save(raw)
        actor = {"user": username, "uid": None, "via": "panel"}
        try:
            result = domain_setup_save.save(draft, config_path=self.config_path,
                                            state_dir=self.state_dir, actor=actor,
                                            request_id=request_id, expected_revision=revision)
        except Exception as error:  # noqa: BLE001 - answered, never a dropped connection
            domain_setup_save.log_error(f"panel save raised {type(error).__name__}: {error}")
            return 500, error_body("save_failed", "The save did not finish. Retry with the "
                                   "same request; the Master resolves it safely."), []
        return answer(result)

    def entry(self, domain):
        """(status, body): one coherent read of a saved entry for editing.
        The marker text is never returned, only whether one is set."""
        if not self.enabled:
            return 403, error_body("saving_disabled", "Saving is not enabled on this Master.")
        code, snapshot = domain_setup_update.snapshot(self.config_path, domain)
        if code == "domain_missing":
            return 404, error_body("domain_missing", f"{domain} is not monitored.")
        if code != "ok":
            return 503, error_body("config_unreadable",
                                   "The saved domain configuration cannot be read.")
        return 200, {"api_version": API_VERSION, **snapshot}

    def update(self, raw, username):
        """(status, body, extra headers) for an accepted edit body; the
        actor is the session's user, as for save."""
        if not self.enabled:
            return 403, error_body("saving_disabled", "Saving is not enabled on this Master."), []
        draft, request_id, revision, domain = parse_update(raw)
        actor = {"user": username, "uid": None, "via": "panel"}
        try:
            result = domain_setup_update.update(
                draft, domain=domain, config_path=self.config_path, state_dir=self.state_dir,
                actor=actor, request_id=request_id, expected_revision=revision)
        except Exception as error:  # noqa: BLE001 - answered, never a dropped connection
            domain_setup_save.log_error(f"panel update raised {type(error).__name__}: {error}")
            return 500, error_body("save_failed", "The save did not finish. Retry with the "
                                   "same request; the Master resolves it safely."), []
        status, body, headers = answer(result)
        if result["code"] == "domain_missing":
            status = 404
        return status, body, headers


def answer(result):
    """(HTTP status, body, extra headers) for a domain_setup_save result."""
    status = HTTP_STATUS[result["status"]]
    body = {"api_version": API_VERSION, "save": {key: result[key] for key in RESULT_KEYS}}
    if not result["saved"]:
        code = result["code"] or ("invalid_draft" if result["status"] == "invalid" else result["status"])
        message = result["message"] or "The draft has problems; nothing was saved."
        body["error"] = {"code": code, "message": message}
    headers = [("Retry-After", BUSY_RETRY_AFTER)] if result["status"] == "busy" else []
    return status, body, headers
