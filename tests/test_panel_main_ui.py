"""Focused loopback browser regressions for the InfraGuard main read-only UI slice:
master/panel/static/servers.js, master-status.js, panel.js, and panel.css.

Serves the real static modules plus synthetic contract-shaped Operator API v1
GET endpoints on a loopback-only HTTP server and drives them in headless Chrome
at desktop (1280x800) and mobile (375x812, 390x844) viewports.

    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_panel_main_ui -v
"""

import functools
import html
import http.server
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "master" / "panel" / "static"
HARNESS = ROOT / "tests" / "fixtures" / "panel_main_ui.html"
PAGE = "/panel_main_ui.html"

BROWSER_TIMEOUT = 120
VIRTUAL_TIME_MS = 25000
BROWSERS = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")

AGENT_DB02 = "11111111-1111-4111-8111-111111111101"
AGENT_EDGE01 = "11111111-1111-4111-8111-111111111102"
AGENT_EDGE02 = "11111111-1111-4111-8111-111111111103"
AGENT_WORKER03 = "11111111-1111-4111-8111-111111111104"
AGENT_WORKER04 = "11111111-1111-4111-8111-111111111105"
AGENT_WORKER05 = "11111111-1111-4111-8111-111111111106"

AGENTS = [
    {
        "agent_id": AGENT_DB02, "hostname": "db-02", "agent_version": "0.3.13",
        "liveness": "online", "last_seen": "2026-11-29T09:29:42Z",
        "enrolled_at": "2026-11-10T08:00:00Z", "highest_severity": "CRITICAL",
        "problems": [{"component": "disk", "severity": "CRITICAL"},
                     {"component": "services", "severity": "WARNING"}],
        "components": [
            {"component": "cpu", "status": "OK", "observed_at": "2026-11-29T09:29:30Z",
             "delivery": "live", "metrics": {"usage_pct": "34"}},
            {"component": "disk", "status": "CRITICAL", "observed_at": "2026-11-29T09:29:30Z",
             "delivery": "live", "metrics": {"mount": "/", "used_pct": "94"}},
            {"component": "services", "status": "WARNING", "observed_at": "2026-11-29T09:29:30Z",
             "delivery": "live", "metrics": {"degraded": "pgbouncer"}},
        ],
        "recent_changes": [
            {"component": "services", "previous_status": "OK", "new_status": "WARNING",
             "observed_at": "2026-11-29T09:10:00Z", "recorded_at": "2026-11-29T09:10:02Z",
             "delivery": "live", "items": {"pgbouncer": "activating"}},
            {"component": "disk", "previous_status": "WARNING", "new_status": "CRITICAL",
             "observed_at": "2026-11-29T08:40:00Z", "recorded_at": "2026-11-29T08:40:03Z",
             "delivery": "live"},
        ],
    },
    {
        "agent_id": AGENT_EDGE01, "hostname": "edge-01", "agent_version": "0.3.13",
        "liveness": "online", "last_seen": "2026-11-29T09:29:51Z",
        "enrolled_at": "2026-11-08T12:15:00Z", "highest_severity": "OK",
        "problems": [], "components": [], "recent_changes": [],
    },
    {
        "agent_id": AGENT_EDGE02, "hostname": "edge-02", "agent_version": None,
        "liveness": "never_seen", "last_seen": None,
        "enrolled_at": "2026-11-29T09:12:00Z", "highest_severity": "OK",
        "problems": [], "components": [], "recent_changes": [],
    },
    {
        "agent_id": AGENT_WORKER03, "hostname": "worker-03", "agent_version": "0.3.12",
        "liveness": "stale", "last_seen": "2026-11-29T09:22:10Z",
        "enrolled_at": "2026-11-05T14:00:00Z", "highest_severity": "WARNING",
        "problems": [{"component": "memory", "severity": "WARNING"}],
        "components": [
            {"component": "memory", "status": "WARNING", "observed_at": "2026-11-29T09:18:00Z",
             "delivery": "delayed", "metrics": {"used_pct": "88"}},
        ],
        "recent_changes": [
            {"component": "memory", "previous_status": "OK", "new_status": "WARNING",
             "observed_at": "2026-11-29T09:18:00Z", "recorded_at": "2026-11-29T09:22:00Z",
             "delivery": "delayed"},
        ],
    },
    {
        "agent_id": AGENT_WORKER04, "hostname": "worker-04", "agent_version": "0.3.13",
        "liveness": "offline", "last_seen": "2026-11-29T08:55:00Z",
        "enrolled_at": "2026-11-05T14:05:00Z", "highest_severity": "CRITICAL",
        "problems": [{"component": "liveness", "severity": "CRITICAL"}],
        "components": [], "recent_changes": [],
    },
    {
        "agent_id": AGENT_WORKER05, "hostname": "worker-05", "agent_version": None,
        "liveness": "unknown", "last_seen": "2026-11-29T08:10:00Z",
        "enrolled_at": "2026-11-05T14:10:00Z", "highest_severity": "OK",
        "problems": [], "components": [], "recent_changes": [],
    },
]

INCIDENTS = [
    {
        "incident_id": "a1b2c3d4e5f60718293a4b5c6d7e8f04", "revision": "3e2f109876543210",
        "agent_id": AGENT_DB02, "hostname": "db-02", "component": "disk", "item": "/",
        "severity": "CRITICAL", "peak_severity": "CRITICAL", "summary": "disk / at 94%",
        "condition": "active", "condition_since": "2026-11-29T08:40:00Z", "recovered_at": None,
        "lifecycle": "closed", "acknowledged_at": "2026-11-29T08:45:00Z",
        "acknowledged_by": {"uid": 1001, "user": "ops-oncall"},
        "closed_at": "2026-11-29T08:52:00Z", "closed_by": {"uid": 1001, "user": "ops-oncall"},
        "close_reason": "WAL cleanup running", "silenced_until": None,
        "incident_silence": {
            "until": "2026-11-29T10:30:00Z", "muted_at": "2026-11-29T09:30:00Z",
            "muted_by": {"uid": 1001, "user": "ops-oncall"}, "reason": "disk drain", "minutes": 60,
        },
        "notified": True, "reported_late": False, "flapping": False, "source": "current",
        "timeline": [{"at": "2026-11-29T08:40:00Z", "event": "condition_started"}],
    },
    {
        "incident_id": "a1b2c3d4e5f60718293a4b5c6d7e8f01", "revision": "9f8e7d6c5b4a3210",
        "agent_id": AGENT_DB02, "hostname": "db-02", "component": "services", "item": "pgbouncer",
        "severity": "WARNING", "peak_severity": "WARNING", "summary": "service pgbouncer activating",
        "condition": "active", "condition_since": "2026-11-29T09:10:00Z", "recovered_at": None,
        "lifecycle": "open", "acknowledged_at": None, "acknowledged_by": None,
        "closed_at": None, "closed_by": None, "close_reason": None,
        "silenced_until": None, "incident_silence": None,
        "notified": True, "reported_late": False, "flapping": False, "source": "current",
        "timeline": [{"at": "2026-11-29T09:10:00Z", "event": "condition_started"}],
    },
]


def find_browser():
    for name in BROWSERS:
        path = shutil.which(name)
        if path:
            return path
    return None


def alerting_payload(scenario, now_s):
    empty = {
        "generated_at": None, "age_seconds": None, "max_age_seconds": 120,
        "run_interval_seconds": None, "alerting_enabled": None, "channels": None,
        "global": None, "routes": None, "preferences": None, "domains": None,
    }
    if scenario == "alerting_missing":
        return 200, {"api_version": "1", "alerting": {"evidence": "missing", **empty}}
    if scenario == "alerting_unreadable":
        return 200, {"api_version": "1", "alerting": {"evidence": "unreadable", **empty}}
    if scenario == "alerting_invalid":
        return 200, {"api_version": "1", "alerting": {"evidence": "invalid", **empty}}
    if scenario == "alerting_stale":
        return 200, {"api_version": "1", "alerting": {
            **empty, "evidence": "stale", "generated_at": now_s - 300, "age_seconds": 300}}
    if scenario == "alerting_future":
        return 200, {"api_version": "1", "alerting": {
            **empty, "evidence": "future", "generated_at": now_s + 90, "age_seconds": None}}
    if scenario == "alerting_502":
        return 502, {"api_version": "1", "error": {
            "code": "upstream_invalid", "message": "The operator API answer is not valid."}}
    if scenario == "alerting_503":
        return 503, {"api_version": "1", "error": {
            "code": "upstream_unavailable", "message": "The operator API cannot be reached."}}
    if scenario == "alerting_504":
        return 504, {"api_version": "1", "error": {
            "code": "upstream_timeout", "message": "The operator API did not answer in time."}}

    gen = now_s - 250 if scenario == "alerting_client_stale" else now_s - 12
    is_ce = scenario == "alerting_config_error"
    is_dis = scenario == "alerting_disabled"
    return 200, {
        "api_version": "1",
        "alerting": {
            "evidence": "fresh", "generated_at": gen, "age_seconds": 12,
            "max_age_seconds": 120, "run_interval_seconds": 30,
            "alerting_enabled": not is_dis, "channels": [] if is_dis else ["telegram"],
            "global": {
                "destination_configured": not is_dis, "masked": None if is_dis else "***7890",
                "delivery": "disabled" if is_dis else ("config_error" if is_ce else "no_recent_failure"),
                "reason": "chat_migrated" if is_ce else None,
                "failing_since": now_s - 1800 if is_ce else None,
                "dropped_at": None, "queued": 2 if is_ce else 0,
            },
            "routes": [],
            "preferences": {
                "state": "ok", "hold": "alerting_disabled" if is_dis else ("silenced" if is_ce else None),
                "held_notes": 3 if is_ce else 0, "adopted": {},
                "suppressed": 0, "legacy": 0,
                "unattributed_queued": None if (is_ce or is_dis) else 0,
            },
            "domains": {},
        },
    }


class SyntheticMainHandler(http.server.BaseHTTPRequestHandler):
    """Serves only the harness page, master/panel/static assets, and synthetic
    GET Operator API v1 routes on loopback."""

    def __init__(self, *args, state, **kwargs):
        self.state = state
        super().__init__(*args, **kwargs)

    def log_message(self, fmt, *args):
        pass

    def send_bytes(self, status, data, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, status, body):
        data = (json.dumps(body) + "\n").encode("utf-8")
        self.send_bytes(status, data, "application/json; charset=utf-8")

    def do_GET(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query, keep_blank_values=True)

        if path == PAGE:
            return self.send_bytes(200, HARNESS.read_bytes(), "text/html; charset=utf-8")

        if path.startswith("/static/"):
            target = (STATIC / path[len("/static/"):]).resolve()
            if target.is_file() and STATIC.resolve() in target.parents:
                ctype = "text/css; charset=utf-8" if target.suffix == ".css" else "text/javascript; charset=utf-8"
                return self.send_bytes(200, target.read_bytes(), ctype)
            return self.send_bytes(404, b"Not found\n", "text/plain; charset=utf-8")

        if path.startswith("/__scenario/"):
            self.state["scenario"] = path[len("/__scenario/"):]
            return self.send_json(200, {"scenario": self.state["scenario"]})

        if path == "/__counts":
            return self.send_json(200, {"total": self.state["api_calls"]})

        if not path.startswith("/api/v1/operator/"):
            return self.send_bytes(404, b"Not found\n", "text/plain; charset=utf-8")

        self.state["api_calls"] += 1
        scenario = self.state["scenario"]
        if scenario == "slow":
            time.sleep(0.25)

        if scenario == "unauthorized":
            return self.send_json(401, {"api_version": "1", "error": {
                "code": "unauthenticated", "message": "Sign in to use the panel."}})
        if scenario == "forbidden":
            return self.send_json(403, {"api_version": "1", "error": {
                "code": "forbidden", "message": "Access denied."}})
        if scenario == "bad_gateway":
            return self.send_json(502, {"api_version": "1", "error": {
                "code": "upstream_invalid", "message": "The operator API answer is not valid."}})
        if scenario == "unavailable":
            return self.send_json(503, {"api_version": "1", "error": {
                "code": "state_unavailable", "message": "Master state cannot be read."}})
        if scenario == "timeout":
            return self.send_json(504, {"api_version": "1", "error": {
                "code": "upstream_timeout", "message": "The operator API did not answer in time."}})

        if path == "/api/v1/operator/alerting/status":
            status, body = alerting_payload(scenario, int(time.time()))
            return self.send_json(status, body)

        if path == "/api/v1/operator/agents":
            if scenario == "empty":
                return self.send_json(200, {"api_version": "1", "agents": [], "next_cursor": None})
            limit = int((qs.get("limit") or ["4"])[0])
            cursor = (qs.get("cursor") or [None])[0]
            if cursor == "page2" and scenario == "page2_503":
                return self.send_json(503, {"api_version": "1", "error": {
                    "code": "state_unavailable", "message": "Second page unavailable."}})
            if cursor == "page2" and scenario == "page2_504":
                return self.send_json(504, {"api_version": "1", "error": {
                    "code": "upstream_timeout", "message": "Second page timed out."}})
            offset = 4 if cursor == "page2" else 0
            page = AGENTS[offset:offset + limit]
            next_c = "page2" if offset + limit < len(AGENTS) else None
            summaries = [{k: v for k, v in a.items() if k not in ("components", "recent_changes")}
                         for a in page]
            return self.send_json(200, {"api_version": "1", "agents": summaries, "next_cursor": next_c})

        if path.startswith("/api/v1/operator/agents/"):
            agent_id = path[len("/api/v1/operator/agents/"):]
            found = next((a for a in AGENTS if a["agent_id"] == agent_id), None)
            if found is None:
                return self.send_json(404, {"api_version": "1", "error": {
                    "code": "not_found", "message": "Agent not found."}})
            return self.send_json(200, {"api_version": "1", "agent": found})

        if path == "/api/v1/operator/incidents":
            if scenario == "incidents_503":
                return self.send_json(503, {"api_version": "1", "error": {
                    "code": "state_unavailable", "message": "Alerting state is unavailable."}})
            if scenario == "partial_join":
                cursor = (qs.get("cursor") or [None])[0]
                next_c = "p2" if cursor is None else "p3"
                return self.send_json(200, {"api_version": "1", "incidents": INCIDENTS[:1], "next_cursor": next_c})
            return self.send_json(200, {"api_version": "1", "incidents": INCIDENTS, "next_cursor": None})

        return self.send_json(404, {"api_version": "1", "error": {
            "code": "not_found", "message": "No such endpoint."}})


def read_result(dom):
    match = re.search(r'<pre id="result"[^>]*>(.*?)</pre>', dom, re.S)
    if not match:
        return None
    text = html.unescape(match.group(1)).strip()
    if text == "PENDING":
        return None
    return json.loads(text)


EXPECTED_DESKTOP_CHECKS = 68
EXPECTED_MOBILE_CHECKS = 10


@unittest.skipUnless(find_browser(), "no Chrome or Chromium binary on PATH; browser checks skipped")
class MainReadOnlyUIBrowserTests(unittest.TestCase):

    def setUp(self):
        self.state = {"scenario": "normal", "api_calls": 0}
        handler = functools.partial(SyntheticMainHandler, state=self.state)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()

        def stop():
            self.server.shutdown()
            self.server.server_close()
            thread.join(timeout=5)

        self.addCleanup(stop)

    def run_suite(self, suite, width, height, frame=False):
        self.state["scenario"] = "normal"
        self.state["api_calls"] = 0
        port = self.server.server_address[1]
        win_w = max(width, 600) if frame else width
        win_h = max(height + 100, 960) if frame else height
        query = f"suite={suite}&frame={width}x{height}" if frame else f"suite={suite}"
        with tempfile.TemporaryDirectory(prefix="ig-main-ui-") as profile:
            command = [
                find_browser(), "--headless=new", "--disable-gpu", "--no-first-run",
                "--no-default-browser-check", "--disable-extensions", "--disable-background-networking",
                f"--user-data-dir={profile}", f"--window-size={win_w},{win_h}",
                "--enable-logging=stderr", "--v=0",
                f"--virtual-time-budget={VIRTUAL_TIME_MS}", "--dump-dom",
                f"http://127.0.0.1:{port}{PAGE}?{query}",
            ]
            done = subprocess.run(command, capture_output=True, text=True, timeout=BROWSER_TIMEOUT,
                                  stdin=subprocess.DEVNULL, env={**os.environ, "TZ": "UTC"})
        self.assertEqual(done.returncode, 0, f"Chrome exited {done.returncode}: {done.stderr[-1500:]}")
        console = [line for line in done.stderr.splitlines()
                   if "CONSOLE" in line and re.search(r"Uncaught|TypeError|ReferenceError|SyntaxError", line)]
        self.assertEqual(console, [], f"browser console errors: {console}")
        result = read_result(done.stdout)
        self.assertIsNotNone(result, f"harness output missing or PENDING: {done.stderr[-800:]}")
        self.assertEqual(result["errors"], [], f"page errors: {result['errors']}")
        failures = "\n".join(f"{f['name']}: {f['detail']}" for f in result["failures"])
        self.assertEqual(result["failed"], 0, f"failed checks ({suite}):\n{failures}")
        self.assertEqual(result["viewport"]["width"], width, f"unexpected viewport width: {result['viewport']}")
        return result

    def test_desktop_1280x800_servers_detail_and_master_status(self):
        result = self.run_suite("desktop", 1280, 800)
        self.assertEqual(result["total"], EXPECTED_DESKTOP_CHECKS)

    def test_mobile_375x812_responsive_and_back_navigation(self):
        result = self.run_suite("mobile375", 375, 812, frame=True)
        self.assertEqual(result["total"], EXPECTED_MOBILE_CHECKS)

    def test_mobile_390x844_responsive_and_split_failure(self):
        result = self.run_suite("mobile390", 390, 844, frame=True)
        self.assertEqual(result["total"], EXPECTED_MOBILE_CHECKS)


class MainUITestSelfChecks(unittest.TestCase):

    def test_paths_exist_and_no_home_leak(self):
        for rel in ("master/panel/static/servers.js", "master/panel/static/master-status.js",
                    "master/panel/static/panel.js", "master/panel/static/panel.css",
                    "tests/fixtures/panel_main_ui.html"):
            self.assertTrue((ROOT / rel).is_file(), rel)
        self.assertNotIn(str(Path.home()), HARNESS.read_text())

    def test_pending_and_result_parser(self):
        self.assertIsNone(read_result('<pre id="result">PENDING</pre>'))
        self.assertEqual(read_result('<pre id="result">{"total":2,"failed":0}</pre>'),
                         {"total": 2, "failed": 0})


if __name__ == "__main__":
    unittest.main()
