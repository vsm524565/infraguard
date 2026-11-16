"""Master access logging: failed requests logged, accepted ones summarised."""

import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

MASTER_DIR = Path(__file__).resolve().parents[1] / "master"
sys.path.insert(0, str(MASTER_DIR))

import receiver


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class RequestSummaryTests(unittest.TestCase):

    def test_no_line_before_the_interval(self):
        clock = FakeClock()
        summary = receiver.RequestSummary(600, clock=clock)

        clock.now += 599
        self.assertIsNone(summary.record("192.168.56.20"))

    def test_line_lists_counts_per_client_and_resets(self):
        clock = FakeClock()
        summary = receiver.RequestSummary(600, clock=clock)

        for _ in range(3):
            summary.record("192.168.56.103")
        summary.record("192.168.56.20")

        clock.now += 600
        line = summary.record("192.168.56.20")

        self.assertEqual(
            line,
            "Accepted 5 requests in the last 600s: "
            "192.168.56.103=3, 192.168.56.20=2",
        )
        self.assertEqual(summary.counts, {})

        clock.now += 1
        self.assertIsNone(summary.record("192.168.56.20"))

    def test_large_fleet_is_summarised_by_client_count(self):
        clock = FakeClock()
        summary = receiver.RequestSummary(600, clock=clock)

        for index in range(11):
            summary.record(f"10.0.0.{index}")

        clock.now += 600
        line = summary.record("10.0.0.0")

        self.assertEqual(line, "Accepted 12 requests in the last 600s: 11 clients")


class AccessLogTests(unittest.TestCase):

    def make_handler(self):
        handler = receiver.InfraGuardHandler.__new__(receiver.InfraGuardHandler)
        handler.client_address = ("192.168.56.20", 40000)
        handler.requestline = "POST /api/v1/messages HTTP/1.1"
        handler.logged = []
        handler.log_message = lambda fmt, *args: handler.logged.append(fmt % args)
        return handler

    def setUp(self):
        clock = FakeClock()
        self.clock = clock
        patcher = patch.object(
            receiver, "REQUEST_SUMMARY", receiver.RequestSummary(600, clock=clock)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_accepted_request_is_not_logged(self):
        handler = self.make_handler()

        with patch.object(receiver, "MASTER_ACCESS_LOG", "errors"):
            handler.log_request(200)

        self.assertEqual(handler.logged, [])
        self.assertEqual(receiver.REQUEST_SUMMARY.counts, {"192.168.56.20": 1})

    def test_failed_request_is_logged(self):
        handler = self.make_handler()

        with patch.object(receiver, "MASTER_ACCESS_LOG", "errors"):
            handler.log_request(403)

        self.assertEqual(len(handler.logged), 1)
        self.assertIn("403", handler.logged[0])
        self.assertEqual(receiver.REQUEST_SUMMARY.counts, {})

    def test_all_mode_logs_accepted_requests_too(self):
        handler = self.make_handler()

        with patch.object(receiver, "MASTER_ACCESS_LOG", "all"):
            handler.log_request(200)

        self.assertEqual(len(handler.logged), 1)

    def test_summary_line_is_printed_when_due(self):
        handler = self.make_handler()
        output = io.StringIO()

        with patch.object(receiver, "MASTER_ACCESS_LOG", "errors"), \
                redirect_stdout(output):
            handler.log_request(200)
            self.clock.now += 600
            handler.log_request(200)

        self.assertEqual(
            output.getvalue(),
            "Accepted 2 requests in the last 600s: 192.168.56.20=2\n",
        )


if __name__ == "__main__":
    unittest.main()
