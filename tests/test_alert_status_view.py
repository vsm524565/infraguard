"""Projection of alerts/channel-status.json (master/alert_status_view.py,
runtime B2): the bounded reader, strict validation, freshness and the
panel's adoption and delivery truth tables. Deterministic clocks; no
network, no Telegram.

    python3 -m unittest tests.test_alert_status_view -v
"""

import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))

import alert_engine  # noqa: E402
import alert_status_view as view  # noqa: E402

T = 1795000300
TOKEN = "123456:ABCDEFabcdef_secret-token"
FULL = "-1004445556667"
SECRETS = (TOKEN, FULL, FULL.lstrip("-"), "Bad Request: chat", "0123456789abcdef")


def source(**changes):
    """A valid status file, as the engine writes it."""
    data = {
        "schema": view.SCHEMA, "schema_version": 1, "generated_at": T,
        "run_interval_seconds": 30, "alerting_enabled": True, "channels": ["telegram"],
        "global": {"destination_configured": True, "masked": "***0301", "delivery": "ok",
                   "reason": None, "failing_since": None, "dropped_at": None, "queued": 0},
        "routes": [{"masked": "***6667", "queued": 3, "delivery": "failing", "reason": None,
                    "failing_since": T - 300, "dropped_at": None}],
        "preferences": {"state": "ok", "hold": None, "held_notes": 0,
                        "adopted": {"example.com": 4, "bee.com": 2, "sea.com": 1},
                        "suppressed": 0, "legacy": 0, "unattributed_queued": 1},
        "domains": {
            "example.com": {"destination": "chat", "earlier_queued": 1,
                            "current": {"delivery": "failing", "reason": None,
                                        "failing_since": T - 300, "dropped_at": None,
                                        "queued": 2}},
            "bee.com": {"destination": "global", "current": None, "earlier_queued": 0},
            "sea.com": {"destination": "none", "current": None, "earlier_queued": 3},
            "gone.com": {"destination": "unconfigured", "current": None, "earlier_queued": 1}},
    }
    data.update(changes)
    return data


def held(hold="silenced", **changes):
    data = source(**changes)
    data["preferences"].update(hold=hold, held_notes=2, adopted={}, unattributed_queued=None)
    data["domains"] = {}
    return data


def fresh(data=None, now=T):
    alerting = view.project(("ok", data or source()), now)
    assert alerting["evidence"] == "fresh", alerting
    return alerting


class Reader(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.path = self.dir / "channel-status.json"

    def read(self, path=None):
        return view.read_status(str(path or self.path))

    def test_missing_and_valid(self):
        self.assertEqual(self.read(), ("missing", None))
        self.path.write_text(json.dumps(source()))
        self.assertEqual(self.read(), ("ok", source()))

    def test_symlink_directory_and_fifo_are_unreadable(self):
        target = self.dir / "real.json"
        target.write_text(json.dumps(source()))
        self.path.symlink_to(target)
        self.assertEqual(self.read(), ("unreadable", None))
        (self.dir / "dir").mkdir()
        self.assertEqual(self.read(self.dir / "dir"), ("unreadable", None))
        os.mkfifo(self.dir / "fifo")      # never blocks: O_NONBLOCK, then not regular
        self.assertEqual(self.read(self.dir / "fifo"), ("unreadable", None))

    @unittest.skipIf(os.geteuid() == 0, "root reads any file")
    def test_permission_denied_is_unreadable(self):
        self.path.write_text(json.dumps(source()))
        self.path.chmod(0)
        self.assertEqual(self.read(), ("unreadable", None))

    def test_size_limit_is_exact(self):
        text = json.dumps(source())
        self.path.write_text(text + " " * (view.MAX_STATUS_BYTES - len(text)))
        self.assertEqual(self.read()[0], "ok")
        self.path.write_text(text + " " * (view.MAX_STATUS_BYTES - len(text) + 1))
        self.assertEqual(self.read(), ("invalid", None))

    def test_malformed_json_is_invalid(self):
        text = json.dumps(source())
        for raw in (b"\xff" + text.encode(), b'{"a": 1, "a": 2}', b'{"a": NaN}',
                    b'{"a": Infinity}', b'{"a": -Infinity}', b'{"a": 1e999}',
                    b"[" * 100000, b"", text.encode()[:-1]):
            with self.subTest(raw=raw[:20]):
                self.path.write_bytes(raw)
                self.assertEqual(self.read(), ("invalid", None))

    def test_operator_body_reads_the_alerts_file(self):
        (self.dir / "alerts").mkdir()
        body = view.operator_body(str(self.dir), T)
        self.assertEqual(body["alerting"]["evidence"], "missing")
        (self.dir / "alerts" / "channel-status.json").write_text(json.dumps(source()))
        body = view.operator_body(str(self.dir), T + 10)
        self.assertEqual((body["api_version"], body["alerting"]["evidence"],
                          body["alerting"]["age_seconds"]), ("1", "fresh", 10))


class Freshness(unittest.TestCase):
    def test_bounds_are_inclusive(self):
        cases = ((T + 120, "fresh", 120), (T + 120.001, "stale", 120), (T + 121, "stale", 121),
                 (T - 5, "fresh", 0), (T - 4.5, "fresh", 0), (T - 5.001, "future", None),
                 (T + 0.9, "fresh", 0))
        for now, evidence, age in cases:
            with self.subTest(now=now):
                alerting = view.project(("ok", source()), now)
                self.assertEqual((alerting["evidence"], alerting["age_seconds"]), (evidence, age))
                self.assertEqual(alerting["generated_at"], T)
                claims = [alerting[claim] for claim in view.CLAIMS]
                if evidence == "fresh":
                    self.assertNotIn(None, claims)
                else:
                    self.assertEqual(claims, [None] * len(view.CLAIMS))

    def test_unusable_files_carry_no_time_and_no_claims(self):
        for kind in ("missing", "unreadable", "invalid"):
            alerting = view.project((kind, None), T)
            self.assertEqual(alerting, {"evidence": kind, "generated_at": None,
                                        "age_seconds": None, "max_age_seconds": 120,
                                        **{claim: None for claim in view.CLAIMS}})
            self.assertEqual(view.check_alerting(alerting), alerting)

    def test_recheck_lowers_and_never_raises(self):
        alerting = fresh()
        self.assertEqual(view.recheck(alerting, T + 60)["age_seconds"], 60)
        stale = view.recheck(alerting, T + 121)
        self.assertEqual((stale["evidence"], stale["global"]), ("stale", None))
        self.assertEqual(view.recheck(alerting, T - 6)["evidence"], "future")
        upstream = view.project(("ok", source()), T + 500)   # stale upstream
        self.assertEqual(view.recheck(upstream, T)["evidence"], "stale")   # panel clock earlier
        self.assertEqual(view.recheck(view.unavailable(), T)["evidence"], "unavailable")


class Projection(unittest.TestCase):
    def test_rename_and_allowlist(self):
        data = source(token=TOKEN, chat_id=FULL)
        data["global"].update(description=f"Bad Request: chat {FULL}", chat_id=FULL)
        data["routes"][0]["key"] = "0123456789abcdef"
        data["preferences"]["token"] = TOKEN
        data["domains"]["example.com"]["chat_id"] = FULL
        data["domains"]["example.com"]["current"]["description"] = TOKEN
        alerting = fresh(data)
        self.assertEqual(alerting["global"]["delivery"], "no_recent_failure")
        self.assertEqual(set(alerting), {"evidence", "generated_at", "age_seconds",
                                         "max_age_seconds", *view.CLAIMS})
        text = json.dumps(alerting)
        for secret in SECRETS:
            self.assertNotIn(secret, text)
        self.assertNotIn('"delivery": "ok"', text)
        self.assertEqual(view.check_alerting(alerting), alerting)
        self.assertEqual(view.check_answer({"api_version": "1", "alerting": alerting}),
                         {"api_version": "1", "alerting": alerting})

    def test_engine_failure_codes_are_the_allowed_reasons(self):
        self.assertEqual(set(view.REASONS), set(alert_engine.FAILURE_TEXT))

    def test_held_status_is_valid_with_empty_adoption(self):
        for hold in view.HOLDS:
            data = held(hold)
            if hold == "alerting_disabled":
                data.update(alerting_enabled=False, channels=[])
                data["global"].update(delivery="disabled", destination_configured=False,
                                      masked=None)
                data["routes"][0]["delivery"] = "disabled"
            if hold == "preferences_unreadable":
                data["preferences"]["state"] = "unreadable"
            with self.subTest(hold=hold):
                self.assertEqual(fresh(data)["preferences"]["hold"], hold)

    def test_malformed_or_contradictory_status_is_invalid(self):
        def change(path, value):
            def apply(data):
                target = data
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
            return apply

        def drop(*path):
            def apply(data):
                target = data
                for key in path[:-1]:
                    target = target[key]
                del target[path[-1]]
            return apply

        routes = [{"masked": "***6667", "queued": 0, "delivery": "ok", "reason": None,
                   "failing_since": None, "dropped_at": None}]
        cases = {
            "schema": change(["schema"], "other"),
            "schema_version bool": change(["schema_version"], True),
            "schema_version 2": change(["schema_version"], 2),
            "generated_at string": change(["generated_at"], str(T)),
            "generated_at bool": change(["generated_at"], True),
            "generated_at nan": change(["generated_at"], float("nan")),
            "generated_at negative": change(["generated_at"], -1),
            "missing claim": drop("domains"),
            "missing unattributed": drop("preferences", "unattributed_queued"),
            "missing dropped_at": drop("global", "dropped_at"),
            "interval zero": change(["run_interval_seconds"], 0),
            "channels type": change(["channels"], "telegram"),
            "channel name": change(["channels"], ["Tele gram"]),
            "channels duplicate": change(["channels"], ["telegram", "telegram"]),
            "enabled mismatch": change(["alerting_enabled"], False),
            "delivery enum": change(["global", "delivery"], "healthy"),
            "delivery renamed in source": change(["global", "delivery"], "no_recent_failure"),
            "raw provider text": change(["routes", 0, "reason"], "Bad Request: chat not found"),
            "reason without config_error": change(["routes", 0, "reason"], "bad_request"),
            "config_error without reason": change(["routes", 0, "delivery"], "config_error"),
            "ok with failing_since": change(["routes"], [dict(routes[0], failing_since=T)]),
            "failing without time": change(["routes"], [dict(routes[0], delivery="failing")]),
            "disabled with telegram": change(["global", "delivery"], "disabled"),
            "full chat id": change(["global", "masked"], FULL),
            "hash as masked": change(["routes", 0, "masked"], "0123456789abcdef"),
            "queued bool": change(["global", "queued"], True),
            "queued negative": change(["global", "queued"], -1),
            "queued float": change(["global", "queued"], 1.0),
            "routes overflow": change(["routes"], routes * (view.MAX_ROUTES + 1)),
            "state enum": change(["preferences", "state"], "broken"),
            "hold enum": change(["preferences", "hold"], "paused"),
            "unreadable without hold": change(["preferences", "state"], "unreadable"),
            "held notes without hold": change(["preferences", "held_notes"], 1),
            "unattributed null without hold": change(["preferences", "unattributed_queued"], None),
            "revision zero": change(["preferences", "adopted", "bee.com"], 0),
            "revision bool": change(["preferences", "adopted", "bee.com"], True),
            "bad domain": change(["preferences", "adopted"], {"Not A Domain": 1}),
            "adopted without row": change(["preferences", "adopted", "ex.com"], 1),
            "row without adoption": drop("preferences", "adopted", "sea.com"),
            "unconfigured adopted": change(["preferences", "adopted", "gone.com"], 1),
            "destination enum": change(["domains", "bee.com", "destination"], "group"),
            "current on global": change(["domains", "bee.com", "current"],
                                        {"delivery": "ok", "reason": None, "failing_since": None,
                                         "dropped_at": None, "queued": 0}),
            "chat without current": change(["domains", "example.com", "current"], None),
            "earlier bool": change(["domains", "bee.com", "earlier_queued"], False),
            "domains type": change(["domains"], []),
        }
        for name, apply in cases.items():
            data = source()
            apply(data)
            with self.subTest(case=name):
                self.assertEqual(view.project(("ok", data), T)["evidence"], "invalid")
        overflow = source()
        overflow["preferences"]["adopted"] = {f"d{n}.com": 1
                                              for n in range(view.MAX_DOMAINS + 1)}
        self.assertEqual(view.project(("ok", overflow), T)["evidence"], "invalid")
        holding = held()
        holding["preferences"]["adopted"] = {"bee.com": 2}
        self.assertEqual(view.project(("ok", holding), T)["evidence"], "invalid")
        holding = held()
        holding["preferences"]["unattributed_queued"] = 0
        self.assertEqual(view.project(("ok", holding), T)["evidence"], "invalid")
        disabled = held("silenced", alerting_enabled=False, channels=[])
        self.assertEqual(view.project(("ok", disabled), T)["evidence"], "invalid")

    def test_projection_answers_are_checked(self):
        good = fresh()
        stale = view.project(("ok", source()), T + 500)
        future = view.project(("ok", source()), T - 500)
        for alerting in (good, stale, future, view.project(("missing", None), T)):
            self.assertEqual(view.check_alerting(copy.deepcopy(alerting)), alerting)
        bad = {
            "unknown evidence": dict(good, evidence="unavailable"),
            "max age": dict(good, max_age_seconds=60),
            "claims on stale": dict(stale, alerting_enabled=True),
            "time on missing": dict(view.project(("missing", None), T), generated_at=T),
            "fresh without age": dict(good, age_seconds=None),
            "future with age": dict(future, age_seconds=3),
            "source enum": dict(good, **{"global": dict(good["global"], delivery="ok")}),
        }
        for name, alerting in bad.items():
            with self.subTest(case=name):
                with self.assertRaises(view.Invalid):
                    view.check_alerting(alerting)
        for body in ({"api_version": "2", "alerting": good}, {"api_version": "1"},
                     {"api_version": "1", "alerting": good, "error": {}}, [good]):
            with self.assertRaises(view.Invalid):
                view.check_answer(body)


class ReviewRound1(unittest.TestCase):
    """B2 review round 1: channel names are an explicit list; oversized
    numbers are invalid evidence, never an exception."""

    BAD_CHANNELS = (["4445556667"], [FULL], ["telegram", "4445556667"], ["telegram2"],
                    ["TELEGRAM"], ["slack"], [TOKEN])

    def test_channels_are_the_supported_list(self):
        import alert_config
        self.assertEqual(view.CHANNELS, alert_config.SUPPORTED_CHANNELS)
        for channels in self.BAD_CHANNELS:
            with self.subTest(channels=channels):
                alerting = view.project(("ok", source(channels=channels)), T)
                self.assertEqual(alerting["evidence"], "invalid")
                self.assertNotIn("4445556667", json.dumps(alerting))
                forged = dict(fresh(), channels=channels)
                with self.assertRaises(view.Invalid):
                    view.check_alerting(forged)

    def numeric_paths(self):
        return (["generated_at"], ["global", "failing_since"], ["global", "dropped_at"],
                ["global", "queued"], ["routes", 0, "failing_since"], ["routes", 0, "queued"],
                ["run_interval_seconds"], ["preferences", "held_notes"],
                ["preferences", "suppressed"], ["preferences", "legacy"],
                ["preferences", "unattributed_queued"], ["preferences", "adopted", "bee.com"],
                ["domains", "example.com", "earlier_queued"],
                ["domains", "example.com", "current", "failing_since"],
                ["domains", "example.com", "current", "queued"])

    def test_oversized_numbers_are_invalid_never_an_exception(self):
        for path in self.numeric_paths():
            for value in (10 ** 400, -(10 ** 400), 10 ** 12, 1e300, -1e300):
                data = source()
                target = data
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                with self.subTest(path=path, value=str(value)[:12]):
                    self.assertEqual(view.project(("ok", data), T)["evidence"], "invalid")
                    if path == ["generated_at"]:
                        continue
                    forged = copy.deepcopy(fresh())
                    target = forged
                    for key in path[:-1]:
                        target = target[key]
                    target[path[-1]] = value
                    with self.assertRaises(view.Invalid):
                        view.check_alerting(forged)
        for value in (10 ** 400, 10 ** 12, 1e300):
            for field in ("generated_at", "age_seconds"):
                with self.subTest(field=field, value=str(value)[:12]):
                    with self.assertRaises(view.Invalid):
                        view.check_alerting(dict(fresh(), **{field: value}))
        self.assertEqual(fresh(source(generated_at=float(T)))["generated_at"], T)

    def test_oversized_number_in_the_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "channel-status.json"
            text = json.dumps(source()).replace(f'"generated_at": {T}',
                                                '"generated_at": 1' + "0" * 400)
            path.write_text(text)
            result = view.read_status(str(path))
            self.assertEqual(result[0], "ok")
            self.assertEqual(view.project(result, T)["evidence"], "invalid")


def saved(revision, mode="telegram", kind="global"):
    destination = None if mode == "none" else {"kind": kind}
    if kind == "chat" and mode != "none":
        destination["chat_id"] = FULL
    return {"revision": revision, "mode": mode, "connection": "default",
            "destination": destination}


class Runtime(unittest.TestCase):
    """The plan's tables (Runtime B2): A1-A8 adoption, D1-D6 delivery."""

    def run_for(self, domain, entry, alerting):
        runtime = view.domain_runtime(domain, entry, alerting)
        self.assertTrue(runtime["integrated"])
        for secret in SECRETS:
            self.assertNotIn(secret, json.dumps(runtime))
        return runtime

    def test_not_fresh_claims_nothing(self):
        for alerting in (view.unavailable(), view.unavailable("invalid"),
                         view.project(("missing", None), T),
                         view.project(("ok", source()), T + 500),
                         view.project(("ok", source()), T - 500)):
            runtime = self.run_for("example.com", saved(4, kind="chat"), alerting)
            self.assertEqual((runtime["adoption"], runtime["delivery"], runtime["alerting_enabled"],
                              runtime["adopted_revision"], runtime["earlier_queued"],
                              runtime["queued"]), ("unknown", "unknown", None, None, None, None))

    def test_holds(self):
        for hold in ("silenced", "preferences_unreadable", "alerting_disabled"):
            data = held(hold)
            if hold == "alerting_disabled":
                data.update(alerting_enabled=False, channels=[])
                data["global"].update(delivery="disabled")
                data["routes"][0]["delivery"] = "disabled"
            if hold == "preferences_unreadable":
                data["preferences"]["state"] = "unreadable"
            runtime = self.run_for("bee.com", saved(2), fresh(data))
            with self.subTest(hold=hold):
                self.assertEqual((runtime["adoption"], runtime["hold"], runtime["delivery"],
                                  runtime["adopted_revision"], runtime["earlier_queued"]),
                                 ("held", hold, "unknown", None, None))
                self.assertEqual(runtime["alerting_enabled"], hold != "alerting_disabled")

    def test_adoption_table(self):
        alerting = fresh()
        cases = (
            ("A4 global", "bee.com", saved(2), "current", 2),
            ("A4 chat", "example.com", saved(4, kind="chat"), "current", 4),
            ("A4 none", "sea.com", saved(1, mode="none"), "current", 1),
            ("A5", "bee.com", saved(3), "pending", 2),
            ("A6", "bee.com", saved(1), "mismatch", 2),
            ("A6 unsaved", "bee.com", None, "mismatch", 2),
            ("A7 unsaved", "new.com", None, "unknown", None),
            ("A7 saved", "new.com", saved(5), "unknown", None),
            ("A7 unconfigured row", "gone.com", None, "unknown", None),
            ("A8 chat saved, global row", "bee.com", saved(2, kind="chat"), "mismatch", 2),
            ("A8 none saved, chat row", "example.com", saved(4, mode="none"), "mismatch", 4),
            ("A8 global saved, none row", "sea.com", saved(1), "mismatch", 1),
        )
        for name, domain, entry, adoption, revision in cases:
            with self.subTest(case=name):
                runtime = self.run_for(domain, entry, alerting)
                self.assertEqual((runtime["adoption"], runtime["adopted_revision"]),
                                 (adoption, revision))
                if adoption != "current":
                    self.assertEqual((runtime["delivery"], runtime["queued"], runtime["reason"]),
                                     ("unknown", None, None))

    def test_delivery_table(self):
        alerting = fresh()
        chat = self.run_for("example.com", saved(4, kind="chat"), alerting)
        self.assertEqual({k: chat[k] for k in ("delivery", "reason", "failing_since", "dropped_at",
                                               "queued", "earlier_queued")},
                         {"delivery": "failing", "reason": None, "failing_since": T - 300,
                          "dropped_at": None, "queued": 2, "earlier_queued": 1})
        glob = self.run_for("bee.com", saved(2), alerting)
        self.assertEqual((glob["delivery"], glob["queued"], glob["earlier_queued"]),
                         ("no_recent_failure", 0, 0))
        none = self.run_for("sea.com", saved(1, mode="none"), alerting)
        self.assertEqual((none["delivery"], none["queued"], none["earlier_queued"]),
                         ("not_applicable", None, 3))
        pending = self.run_for("example.com", saved(5, kind="chat"), alerting)
        self.assertEqual((pending["delivery"], pending["earlier_queued"]), ("unknown", 1))
        unknown = self.run_for("new.com", None, alerting)
        self.assertEqual((unknown["delivery"], unknown["earlier_queued"]), ("unknown", 0))

    def test_earlier_route_never_sets_current_delivery(self):
        """The route list says ***6667 is failing; the domain's current
        route is a different, healthy chat: only `current` counts."""
        data = source()
        data["domains"]["example.com"]["current"] = {
            "delivery": "ok", "reason": None, "failing_since": None, "dropped_at": None,
            "queued": 0}
        runtime = self.run_for("example.com", saved(4, kind="chat"), fresh(data))
        self.assertEqual((runtime["delivery"], runtime["queued"], runtime["earlier_queued"]),
                         ("no_recent_failure", 0, 1))
        data["domains"]["example.com"]["current"] = {
            "delivery": "failing", "reason": None, "failing_since": None, "dropped_at": T - 50,
            "queued": 0}
        runtime = self.run_for("example.com", saved(4, kind="chat"), fresh(data))
        self.assertEqual((runtime["delivery"], runtime["dropped_at"]), ("failing", T - 50))


if __name__ == "__main__":
    unittest.main()
