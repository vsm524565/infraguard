"""Panel-local server analysis review (read-only). Design: docs/architecture/server-analysis.md.

    POST /api/v1/panel/onboarding/analysis/preview   {analysis}

Served by the authenticated panel process (app.py) with the same checks as
the other panel POSTs: session, exact Origin and Sec-Fetch-Site, session
CSRF token, Content-Length framing, deadline body reader
(domain_writes.check_save with this size). It calls
master/server_analysis.py, which does no I/O: nothing is written, looked up
or executed, and it does not depend on saving being enabled. Answer:
{"api_version": "1", "analysis": {"valid", "problems", "review"}}; an invalid
document is 422 with error code invalid_analysis (no value is echoed).
"""

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import server_analysis  # noqa: E402
from domain_writes import PANEL_PREFIX, _no_duplicates  # noqa: E402
from panel_gateway import API_VERSION, Refusal, error_body  # noqa: E402

PREVIEW_PATH = PANEL_PREFIX + "/onboarding/analysis/preview"
MAX_BODY_BYTES = server_analysis.MAX_BYTES + 1024


def is_route(route):
    return route == PREVIEW_PATH


def parse(raw):
    if len(raw) > MAX_BODY_BYTES:
        raise Refusal(413, "invalid_request", f"Request body over {MAX_BODY_BYTES} bytes.")
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Refusal(400, "invalid_request", "The body must be one JSON object without duplicate keys.") from None
    if not isinstance(body, dict) or set(body) != {"analysis"}:
        raise Refusal(400, "invalid_request", "The body must have exactly analysis.")
    return body["analysis"]


def preview(raw, username):
    """(status, body, extra headers) for an accepted body."""
    document = parse(raw)
    try:
        result = server_analysis.review(document)
    except Exception:  # noqa: BLE001 - answered, never a dropped connection
        return 500, error_body("analysis_failed", "The review did not finish."), []
    body = {"api_version": API_VERSION, "analysis": result}
    if not result["valid"]:
        body["error"] = {"code": "invalid_analysis", "message": "The analysis document is not valid."}
        return 422, body, []
    return 200, body, []
