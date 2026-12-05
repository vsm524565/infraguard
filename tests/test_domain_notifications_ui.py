"""Browser regressions for the panel's domain notifications runtime evidence
(master/panel/static/domain-notifications.js and domain-notifications-client.js).

The harness page (tests/fixtures/domain_notifications_ui.html) imports the real
static modules and drives them with a fake client, a fake monotonic clock and
manual timers: freshness expiry at the 120 s boundary, edit/review redraws,
leaving and re-entering, failed refreshes (network, thrown, 401, 403, 503,
unreadable) and recovery, exact retry bytes and the revision-change guard.

This runner serves the page and master/panel/static from a loopback-only
server on an allocated port, loads it in headless Chrome with a temporary
profile, and fails on a browser error, a timeout, missing or PENDING output,
an unexpected request, a changed check count, or any failed check. Without a
Chrome or Chromium binary the test is skipped and says so.

    python3 -m unittest tests.test_domain_notifications_ui -v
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
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "master" / "panel" / "static"
HARNESS = ROOT / "tests" / "fixtures" / "domain_notifications_ui.html"
PAGE = "/domain_notifications_ui.html"

EXPECTED_CHECKS = 141     # change only together with the harness
BROWSER_TIMEOUT = 120     # seconds, wall clock
VIRTUAL_TIME_MS = 30000   # Chrome virtual time budget for the page
BROWSERS = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")


def find_browser():
    for name in BROWSERS:
        path = shutil.which(name)
        if path:
            return path
    return None


class HarnessHandler(http.server.SimpleHTTPRequestHandler):
    """Serves exactly the harness page and files under master/panel/static.
    Anything else is a 404 and is recorded, so the test fails on it."""

    def __init__(self, *args, record, **kwargs):
        self.record = record
        super().__init__(*args, directory=str(STATIC), **kwargs)

    def translate_path(self, path):
        clean = path.split("?", 1)[0].split("#", 1)[0]
        if clean == PAGE:
            return str(HARNESS)
        if clean.startswith("/static/"):
            target = (STATIC / clean[len("/static/"):]).resolve()
            if target.is_file() and STATIC.resolve() in target.parents:
                return str(target)
        return str(STATIC / "__not_served__")

    def send_response(self, code, message=None):
        self.record.append((code, self.path))
        super().send_response(code, message)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, *args):
        pass


def read_result(dom):
    """The #result JSON, or None when the page never wrote it."""
    match = re.search(r'<pre id="result"[^>]*>(.*?)</pre>', dom, re.S)
    if not match:
        return None
    text = html.unescape(match.group(1)).strip()
    if text == "PENDING":
        return None
    return json.loads(text)


@unittest.skipUnless(find_browser(), "no Chrome or Chromium binary on PATH "
                     f"(looked for {', '.join(BROWSERS)}); browser regressions not run")
class NotificationsRuntimeBrowser(unittest.TestCase):

    def setUp(self):
        self.requests = []
        handler = functools.partial(HarnessHandler, record=self.requests)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()

        def stop():
            self.server.shutdown()
            self.server.server_close()
            thread.join(timeout=5)

        self.addCleanup(stop)
        profile = tempfile.TemporaryDirectory(prefix="ig-notify-ui-")
        self.addCleanup(profile.cleanup)
        self.profile = profile.name

    def run_browser(self):
        port = self.server.server_address[1]
        command = [
            find_browser(), "--headless=new", "--disable-gpu", "--no-first-run",
            "--no-default-browser-check", "--disable-extensions", "--disable-background-networking",
            f"--user-data-dir={self.profile}", "--enable-logging=stderr", "--v=0",
            f"--virtual-time-budget={VIRTUAL_TIME_MS}", "--dump-dom",
            f"http://127.0.0.1:{port}{PAGE}",
        ]
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=BROWSER_TIMEOUT,
                                  stdin=subprocess.DEVNULL, env={**os.environ, "TZ": "UTC"})
        except subprocess.TimeoutExpired:
            self.fail(f"headless Chrome did not finish within {BROWSER_TIMEOUT}s")
        return done

    def test_runtime_evidence_regressions(self):
        done = self.run_browser()
        self.assertEqual(done.returncode, 0, f"Chrome exited {done.returncode}: {done.stderr[-2000:]}")

        console = [line for line in done.stderr.splitlines()
                   if "CONSOLE" in line and re.search(r"Uncaught|Error", line)]
        self.assertEqual(console, [], "browser console errors")

        unexpected = [(code, path) for code, path in self.requests if code != 200]
        self.assertEqual(unexpected, [], "requests the harness should not make")
        self.assertIn((200, PAGE), self.requests)

        result = read_result(done.stdout)
        self.assertIsNotNone(result, "harness output missing or still PENDING "
                                     f"(browser stderr tail: {done.stderr[-1000:]})")
        self.assertEqual(result["errors"], [], "browser errors captured by the page")
        failures = "\n".join(f"{f['name']}: {f['detail'][:300]}" for f in result["failures"])
        self.assertEqual(result["failed"], 0, f"failed browser checks:\n{failures}")
        self.assertEqual(result["total"], EXPECTED_CHECKS,
                         "check count changed: update EXPECTED_CHECKS only with the harness")


class RunnerSelfChecks(unittest.TestCase):
    """The runner's own failure detection, without a browser."""

    def test_pending_or_missing_output_is_none(self):
        self.assertIsNone(read_result('<pre id="result">PENDING</pre>'))
        self.assertIsNone(read_result("<html></html>"))

    def test_result_is_parsed_and_unescaped(self):
        dom = '<pre id="result" data-done="1">{"total": 1, "failed": 0, "failures": [], "errors": ["a &amp; b"]}</pre>'
        self.assertEqual(read_result(dom), {"total": 1, "failed": 0, "failures": [], "errors": ["a & b"]})

    def test_only_the_page_and_static_files_are_served(self):
        handler = HarnessHandler.__new__(HarnessHandler)
        self.assertEqual(handler.translate_path(PAGE + "?x=1"), str(HARNESS))
        self.assertEqual(handler.translate_path("/static/domain-notifications.js"),
                         str((STATIC / "domain-notifications.js").resolve()))
        for path in ("/static/../../app.py", "/tests/test_domain_notifications_ui.py",
                     "/static/missing.js", "/"):
            self.assertTrue(handler.translate_path(path).endswith("__not_served__"), path)

    def test_paths_are_inside_the_repository(self):
        self.assertTrue(HARNESS.is_file())
        self.assertTrue((STATIC / "domain-notifications.js").is_file())
        self.assertNotIn(str(Path.home()), HARNESS.read_text())


if __name__ == "__main__":
    unittest.main()
