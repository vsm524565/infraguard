"""Operator read projections (roadmap step 2, read-only slice).

Fleet and incident lists and details from synthetic Master state:
missing fields, ignored files, bounded and paginated output, errors,
and that raw registry fields and secrets are never passed through.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))
sys.path.insert(0, str(ROOT / "tests"))

import operator_fixtures as fx  # noqa: E402
from operator_view import MAX_PAGE, OperatorView, ViewError, encode_cursor  # noqa: E402

AS_ROOT = os.geteuid() == 0  # root reads unreadable files, so those tests cannot run


class ViewTestCase(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = fx.build(self.root)
        self.view = OperatorView(self.state, now=fx.NOW)

    def error(self, call, *args):
        with self.assertRaises(ViewError) as caught:
            call(*args)
        return caught.exception.status, caught.exception.code


class FleetTests(ViewTestCase):

    def test_agents_list_is_ordered_and_complete(self):
        agents = self.view.agents()["agents"]

        # Ordered by hostname; an Agent without one sorts first.
        self.assertEqual([a["agent_id"] for a in agents], [fx.NEVER, fx.OFFLINE, fx.ONLINE])
        web = agents[2]
        self.assertEqual((web["hostname"], web["agent_version"], web["liveness"], web["last_seen"]),
                         ("web-01", "0.3.13", "online", fx.iso(fx.NOW - 20)))
        self.assertEqual(web["highest_severity"], "CRITICAL")
        self.assertEqual(web["problems"], [{"component": "disk", "severity": "CRITICAL"}])

    def test_never_seen_differs_from_offline(self):
        by_id = {a["agent_id"]: a for a in self.view.agents()["agents"]}

        never = by_id[fx.NEVER]
        self.assertEqual((never["liveness"], never["last_seen"], never["hostname"], never["agent_version"]),
                         ("never_seen", None, None, None))
        self.assertEqual(never["problems"], [])

        offline = by_id[fx.OFFLINE]
        self.assertEqual(offline["liveness"], "offline")
        self.assertEqual(offline["last_seen"], fx.iso(fx.NOW - 900))
        self.assertEqual(offline["problems"], [{"component": "liveness", "severity": "CRITICAL"},
                                               {"component": "memory", "severity": "WARNING"}])

    def test_raw_registry_fields_never_appear(self):
        text = json.dumps(self.view.agents()) + json.dumps(self.view.agent(fx.ONLINE))

        for raw in ("public_key", "SECRETLOOKINGKEY", "enrollment_status", "last_heartbeat_timestamp"):
            self.assertNotIn(raw, text)

    def test_unrelated_files_in_the_registry_are_skipped(self):
        registry = self.state / "registry"
        for name in (f"{fx.NEVER}.tmp", ".registry-abc123", ".lock", "README",
                     "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"):
            (registry / name).write_text("{broken")
        ids = [a["agent_id"] for a in self.view.agents()["agents"]]

        self.assertEqual(ids, [fx.NEVER, fx.OFFLINE, fx.ONLINE])

    def test_damaged_record_is_503_not_skipped_or_404(self):
        """An enrolled server must not vanish from an apparently complete
        fleet: a record at a valid Agent ID that is not a JSON object
        fails the list and the detail."""
        record = self.state / "registry" / fx.NEVER
        for content in ("{broken", "", "[]", '"text"', "null", "\xff\xfe"):
            with self.subTest(content=content):
                record.write_bytes(content.encode("latin-1"))
                self.assertEqual(self.error(self.view.agents), (503, "state_unavailable"))
                self.assertEqual(self.error(self.view.agent, fx.NEVER), (503, "state_unavailable"))
                # Other Agents' detail still answers.
                self.assertEqual(self.view.agent(fx.ONLINE)["agent"]["hostname"], "web-01")

    def test_damaged_record_message_names_the_agent_not_the_path(self):
        (self.state / "registry" / fx.NEVER).write_text("{broken")
        with self.assertRaises(ViewError) as caught:
            self.view.agents()
        self.assertIn(fx.NEVER, caught.exception.message)
        self.assertNotIn(str(self.state), caught.exception.message)

    def test_record_removed_after_listing_is_absent(self):
        import operator_view
        real = operator_view.list_dir
        ghost = self.state / "registry" / "55555555-5555-4555-8555-555555555555"

        def with_ghost(path):
            entries = real(path)
            return entries + [ghost] if Path(path) == self.state / "registry" else entries

        operator_view.list_dir = with_ghost
        self.addCleanup(setattr, operator_view, "list_dir", real)
        ids = [a["agent_id"] for a in self.view.agents()["agents"]]

        self.assertEqual(ids, [fx.NEVER, fx.OFFLINE, fx.ONLINE])
        self.assertEqual(self.error(self.view.agent, ghost.name), (404, "not_found"))

    def test_pagination_is_stable_and_bounded(self):
        first = self.view.agents(limit="2")
        second = self.view.agents(limit="2", cursor=first["next_cursor"])

        self.assertEqual(len(first["agents"]), 2)
        self.assertIsNotNone(first["next_cursor"])
        self.assertEqual([a["agent_id"] for a in second["agents"]], [fx.ONLINE])
        self.assertIsNone(second["next_cursor"])

        for bad in ("0", str(MAX_PAGE + 1), "-1", "ten", ""):
            with self.subTest(limit=bad):
                self.assertEqual(self.error(self.view.agents, bad), (400, "invalid_request"))
        for bad in ("nope", "e30", "WyJhIl0"):  # garbage, {}, ["a"]
            with self.subTest(cursor=bad):
                self.assertEqual(self.error(self.view.agents, None, bad), (400, "invalid_request"))

    def test_limits_are_ascii_digits_only(self):
        # "²" passes str.isdigit() but int() rejects it; "١" (Arabic-Indic
        # one) passes both. Neither is a limit.
        for bad in ("\u00b2", "\u0661", "\uff11", "1 ", " 1", "+1", "1.0", "0001000000"):
            with self.subTest(limit=bad):
                self.assertEqual(self.error(self.view.agents, bad), (400, "invalid_request"))
                self.assertEqual(self.error(self.view.incidents, None, bad), (400, "invalid_request"))
        self.assertEqual(self.error(self.view.agent, fx.ONLINE, "\u00b2"), (400, "invalid_request"))
        self.assertEqual(len(self.view.agents(limit="0002")["agents"]), 2)

    def test_cursor_field_types_must_match_the_list(self):
        agents_cursor = self.view.agents(limit="1")["next_cursor"]
        cases = [
            (self.view.agents, [1, "x"]),
            (self.view.agents, ["a", None]),
            (self.view.agents, ["a", ["b"]]),
            (self.view.incidents, ["a", "b"]),
            (self.view.incidents, [True, "x"]),
            (self.view.incidents, [1.5, "x"]),
        ]
        for call, key in cases:
            with self.subTest(call=call.__name__, key=key):
                cursor = encode_cursor(key)
                if call == self.view.agents:
                    self.assertEqual(self.error(call, None, cursor), (400, "invalid_request"))
                else:
                    self.assertEqual(self.error(call, "all", None, cursor), (400, "invalid_request"))
        # A cursor from the other list has the wrong field types.
        self.assertEqual(self.error(self.view.incidents, "all", None, agents_cursor),
                         (400, "invalid_request"))

    def test_page_size_is_capped_with_a_large_fleet(self):
        registry = self.state / "registry"
        for index in range(MAX_PAGE + 20):
            agent_id = f"00000000-0000-4000-8000-{index:012d}"
            fx.write_json(registry / agent_id, {"agent_id": agent_id, "hostname": f"h{index:04d}",
                                                "agent_status": "online",
                                                "last_heartbeat_timestamp": fx.iso(fx.NOW)})
        page = self.view.agents(limit=str(MAX_PAGE))

        self.assertEqual(len(page["agents"]), MAX_PAGE)
        self.assertIsNotNone(page["next_cursor"])
        self.assertEqual(len(self.view.agents()["agents"]), 100)  # default page

    def test_agent_detail(self):
        agent = self.view.agent(fx.ONLINE)["agent"]

        self.assertEqual([c["component"] for c in agent["components"]], ["cpu", "disk", "services"])
        disk = agent["components"][1]
        self.assertEqual((disk["status"], disk["observed_at"], disk["delivery"], disk["metrics"]),
                         ("CRITICAL", fx.iso(fx.NOW - 60), "live", {"usage_percent": "93"}))

        changes = agent["recent_changes"]
        self.assertEqual([(c["component"], c["new_status"]) for c in changes],
                         [("disk", "CRITICAL"), ("services", "OK"), ("services", "CRITICAL")])
        self.assertEqual(changes[1]["delivery"], "delayed")
        self.assertEqual(changes[1]["items"], {"cron": "RUNNING"})

    def test_recent_changes_are_bounded(self):
        self.assertEqual(len(self.view.agent(fx.ONLINE, changes="1")["agent"]["recent_changes"]), 1)
        self.assertEqual(self.error(self.view.agent, fx.ONLINE, "101"), (400, "invalid_request"))

    def test_agent_detail_without_results(self):
        agent = self.view.agent(fx.NEVER)["agent"]
        self.assertEqual((agent["components"], agent["recent_changes"]), ([], []))

    def test_unknown_and_malformed_agent_ids(self):
        self.assertEqual(self.error(self.view.agent, "44444444-4444-4444-8444-444444444444"),
                         (404, "not_found"))
        for bad in ("../registry", "not-a-uuid", "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA", ""):
            with self.subTest(agent_id=bad):
                self.assertEqual(self.error(self.view.agent, bad), (400, "invalid_request"))

    def test_unreadable_state_is_503_not_empty(self):
        view = OperatorView(self.root / "missing", now=fx.NOW)

        self.assertEqual(self.error(view.agents), (503, "state_unavailable"))
        self.assertEqual(self.error(view.incidents), (503, "state_unavailable"))

    @unittest.skipIf(AS_ROOT, "root can read a mode 000 directory")
    def test_unreadable_registry_is_503_not_empty(self):
        registry = self.state / "registry"
        registry.chmod(0)
        self.addCleanup(registry.chmod, 0o755)

        self.assertEqual(self.error(self.view.agents), (503, "state_unavailable"))
        self.assertEqual(self.error(self.view.agent, fx.ONLINE), (503, "state_unavailable"))

    @unittest.skipIf(AS_ROOT, "root can read a mode 000 file")
    def test_unreadable_record_is_503_not_404(self):
        record = self.state / "registry" / fx.ONLINE
        record.chmod(0)
        self.addCleanup(record.chmod, 0o644)

        self.assertEqual(self.error(self.view.agent, fx.ONLINE), (503, "state_unavailable"))
        self.assertEqual(self.error(self.view.agents), (503, "state_unavailable"))
        # An Agent that is simply not enrolled is still 404.
        self.assertEqual(self.error(self.view.agent, "44444444-4444-4444-8444-444444444444"),
                         (404, "not_found"))

    @unittest.skipIf(AS_ROOT, "root can read a mode 000 directory")
    def test_unreadable_results_and_incidents_are_503(self):
        latest = self.state / "diagnostics" / fx.ONLINE / "latest"
        latest.chmod(0)
        self.addCleanup(latest.chmod, 0o755)
        self.assertEqual(self.error(self.view.agent, fx.ONLINE), (503, "state_unavailable"))
        latest.chmod(0o755)

        incidents = self.state / "alerts" / "incidents" / "open"
        incidents.chmod(0)
        self.addCleanup(incidents.chmod, 0o755)
        self.assertEqual(self.error(self.view.incidents), (503, "state_unavailable"))
        self.assertEqual(self.error(self.view.incident, fx.INCIDENT_DISK), (503, "state_unavailable"))

    def test_absent_directories_are_empty_not_errors(self):
        # A readable Master where nothing has been recorded yet.
        bare = self.root / "bare"
        (bare / "registry").mkdir(parents=True)
        fx.write_json(bare / "registry" / fx.ONLINE, {"agent_id": fx.ONLINE, "hostname": "web-01"})
        view = OperatorView(bare, now=fx.NOW)

        self.assertEqual(view.agent(fx.ONLINE)["agent"]["components"], [])
        self.assertEqual(view.incidents(condition="all")["incidents"], [])
        self.assertEqual(self.error(view.incident, fx.INCIDENT_DISK), (404, "not_found"))

    def test_empty_master(self):
        empty = self.root / "empty"
        empty.mkdir()
        view = OperatorView(empty, now=fx.NOW)

        self.assertEqual(view.agents(), {"api_version": "1", "agents": [], "next_cursor": None})
        self.assertEqual(view.incidents()["incidents"], [])


class IncidentTests(ViewTestCase):

    def test_default_lists_active_incidents_newest_first(self):
        incidents = self.view.incidents()["incidents"]

        self.assertEqual([i["incident_id"] for i in incidents], [fx.INCIDENT_DISK, fx.INCIDENT_OFFLINE])
        disk = incidents[0]
        self.assertEqual((disk["hostname"], disk["component"], disk["item"], disk["severity"],
                          disk["condition"], disk["lifecycle"], disk["condition_since"]),
                         ("web-01", "disk", None, "CRITICAL", "active", "open", fx.iso(fx.NOW - 600)))

    def test_condition_filters_and_history(self):
        recovered = self.view.incidents(condition="recovered")["incidents"]
        everything = self.view.incidents(condition="all")["incidents"]

        self.assertEqual([i["incident_id"] for i in recovered], [fx.INCIDENT_CRON])
        cron = recovered[0]
        self.assertEqual((cron["component"], cron["item"], cron["lifecycle"], cron["recovered_at"],
                          cron["reported_late"]),
                         ("services", "cron", "acknowledged", fx.iso(fx.NOW - 3000), True))
        self.assertEqual([i["incident_id"] for i in everything],
                         [fx.INCIDENT_DISK, fx.INCIDENT_OFFLINE, fx.INCIDENT_CRON, fx.INCIDENT_OLD])
        self.assertEqual(everything[-1]["source"], "history")
        self.assertEqual(self.error(self.view.incidents, "open"), (400, "invalid_request"))

    def test_silence_state(self):
        by_id = {i["incident_id"]: i for i in self.view.incidents()["incidents"]}

        self.assertEqual(by_id[fx.INCIDENT_OFFLINE]["silenced_until"], fx.iso(fx.NOW + 3600))
        self.assertIsNone(by_id[fx.INCIDENT_DISK]["silenced_until"])  # its silence expired

    def mute(self, incident_id, **fields):
        path = self.state / "alerts" / "incidents" / "open" / f"{incident_id}.json"
        record = json.loads(path.read_text())
        record.update(dict({"mute_until": fx.NOW + 1800, "muted_at": fx.NOW, "mute_minutes": 30,
                            "muted_by": {"uid": 1001, "user": "ops"}, "mute_reason": "swap"}, **fields))
        path.write_text(json.dumps(record))

    def test_incident_silence_and_server_silence_are_separate(self):
        self.mute(fx.INCIDENT_OFFLINE)                       # its server is silenced too
        by_id = {i["incident_id"]: i for i in self.view.incidents()["incidents"]}
        offline = by_id[fx.INCIDENT_OFFLINE]
        self.assertEqual(offline["silenced_until"], fx.iso(fx.NOW + 3600))     # Agent silence unchanged
        self.assertEqual(offline["incident_silence"], {
            "until": fx.iso(fx.NOW + 1800), "muted_at": fx.iso(fx.NOW),
            "muted_by": {"uid": 1001, "user": "ops"}, "reason": "swap", "minutes": 30})
        self.assertIsNone(by_id[fx.INCIDENT_DISK]["incident_silence"])          # no silence of its own
        self.assertEqual(self.view.incident(fx.INCIDENT_OFFLINE)["incident"]["incident_silence"],
                         offline["incident_silence"])

    def test_incident_silence_only_while_in_force_and_on_an_active_occurrence(self):
        self.mute(fx.INCIDENT_DISK)
        self.mute(fx.INCIDENT_CRON)                          # recovered
        self.assertIsNotNone(OperatorView(self.state, now=fx.NOW + 1799).incident(fx.INCIDENT_DISK)["incident"]["incident_silence"])
        self.assertIsNone(OperatorView(self.state, now=fx.NOW + 1800).incident(fx.INCIDENT_DISK)["incident"]["incident_silence"])
        self.assertIsNone(self.view.incident(fx.INCIDENT_CRON)["incident"]["incident_silence"])
        self.assertIsNone(self.view.incident(fx.INCIDENT_OLD)["incident"]["incident_silence"])   # history, none
        self.mute(fx.INCIDENT_DISK, mute_until="later")
        self.assertIsNone(self.view.incident(fx.INCIDENT_DISK)["incident"]["incident_silence"])

    def test_revision_changes_with_the_incident(self):
        before = self.view.incident(fx.INCIDENT_DISK)["incident"]["revision"]
        path = self.state / "alerts" / "incidents" / "open" / f"{fx.INCIDENT_DISK}.json"
        data = json.loads(path.read_text())
        data["acknowledged"] = True
        path.write_text(json.dumps(data))
        after = self.view.incident(fx.INCIDENT_DISK)["incident"]

        self.assertNotEqual(before, after["revision"])
        self.assertEqual(after["lifecycle"], "acknowledged")

    def test_acknowledgement_actor_and_time(self):
        path = self.state / "alerts" / "incidents" / "open" / f"{fx.INCIDENT_DISK}.json"
        base = json.loads(path.read_text())
        cases = [
            ("written by the acknowledge action", {"acknowledged": True, "acknowledged_at": fx.NOW,
                                                    "acknowledged_by": {"uid": 1000, "user": "vivek"}},
             fx.iso(fx.NOW), {"uid": 1000, "user": "vivek"}),
            ("user unknown", {"acknowledged": True, "acknowledged_at": fx.NOW,
                              "acknowledged_by": {"uid": 1000, "user": None}},
             fx.iso(fx.NOW), {"uid": 1000, "user": None}),
            ("older record without an actor", {"acknowledged": True}, None, None),
            ("malformed actor", {"acknowledged": True, "acknowledged_at": "noon",
                                 "acknowledged_by": {"uid": "0", "user": 7}}, None, None),
            ("bool is not a UID", {"acknowledged": True, "acknowledged_by": {"uid": True}}, None, None),
            ("actor left on an unacknowledged record", {"acknowledged": False, "acknowledged_at": fx.NOW,
                                                         "acknowledged_by": {"uid": 1000}}, None, None),
        ]
        for name, fields, at, actor in cases:
            with self.subTest(name):
                record = {key: value for key, value in base.items()
                          if key not in ("acknowledged_at", "acknowledged_by")}
                record.update(fields)
                path.write_text(json.dumps(record))
                incident = self.view.incident(fx.INCIDENT_DISK)["incident"]
                self.assertEqual((incident["acknowledged_at"], incident["acknowledged_by"]), (at, actor))
        listed = {row["incident_id"]: row for row in self.view.incidents()["incidents"]}
        self.assertIn("acknowledged_by", listed[fx.INCIDENT_DISK])
        self.assertIsNone(listed[fx.INCIDENT_OFFLINE]["acknowledged_by"])

    def test_closure_lifecycle_and_fields(self):
        path = self.state / "alerts" / "incidents" / "open" / f"{fx.INCIDENT_DISK}.json"
        base = json.loads(path.read_text())
        actor = {"uid": 1000, "user": "vivek"}
        cases = [
            ("closed, not acknowledged", {"closed_at": fx.NOW, "closed_by": actor, "close_reason": "replaced"},
             ("closed", fx.iso(fx.NOW), actor, "replaced", None)),
            ("closed and acknowledged: closed wins, acknowledgement kept",
             {"closed_at": fx.NOW, "closed_by": actor, "close_reason": "replaced", "acknowledged": True,
              "acknowledged_at": fx.NOW - 60, "acknowledged_by": actor},
             ("closed", fx.iso(fx.NOW), actor, "replaced", fx.iso(fx.NOW - 60))),
            ("legacy record without closure", {}, ("open", None, None, None, None)),
            ("malformed actor and reason", {"closed_at": fx.NOW, "closed_by": {"uid": "0"}, "close_reason": 7},
             ("closed", fx.iso(fx.NOW), None, None, None)),
            ("closed_at not a time", {"closed_at": "noon", "closed_by": actor, "close_reason": "x"},
             ("open", None, None, None, None)),
            ("closed_at a bool", {"closed_at": True, "closed_by": actor, "close_reason": "x"},
             ("open", None, None, None, None)),
        ]
        for name, fields, expected in cases:
            with self.subTest(name):
                record = {k: v for k, v in base.items() if not k.startswith(("closed", "close_", "acknowledged_"))}
                record["acknowledged"] = False
                record.update(fields)
                path.write_text(json.dumps(record))
                incident = self.view.incident(fx.INCIDENT_DISK)["incident"]
                self.assertEqual((incident["lifecycle"], incident["closed_at"], incident["closed_by"],
                                  incident["close_reason"], incident["acknowledged_at"]), expected)

    def test_a_closed_active_incident_stays_in_active_reads_and_agent_problems(self):
        path = self.state / "alerts" / "incidents" / "open" / f"{fx.INCIDENT_DISK}.json"
        agent_before = self.view.agent(fx.ONLINE)["agent"]["problems"]
        record = json.loads(path.read_text())
        record.update(closed_at=fx.NOW, closed_by={"uid": 0, "user": "root"}, close_reason="replaced")
        path.write_text(json.dumps(record))
        active = {row["incident_id"]: row for row in self.view.incidents()["incidents"]}
        self.assertEqual(active[fx.INCIDENT_DISK]["lifecycle"], "closed")
        self.assertEqual(self.view.agent(fx.ONLINE)["agent"]["problems"], agent_before)

    def test_archived_closure_is_readable(self):
        history = self.state / "alerts" / "incidents" / "history" / "2026-10.jsonl"
        lines = [json.loads(line) for line in history.read_text().splitlines()]
        old = next(row for row in lines if row["id"] == fx.INCIDENT_OLD)
        old.update(closed_at=fx.NOW - 86400, closed_by={"uid": 1000, "user": None}, close_reason="archived close")
        history.write_text("".join(json.dumps(row) + "\n" for row in lines))
        incident = self.view.incident(fx.INCIDENT_OLD)["incident"]
        self.assertEqual((incident["source"], incident["lifecycle"], incident["close_reason"], incident["closed_by"]),
                         ("history", "closed", "archived close", {"uid": 1000, "user": None}))

    def test_incident_detail_and_timeline(self):
        cron = self.view.incident(fx.INCIDENT_CRON)["incident"]
        old = self.view.incident(fx.INCIDENT_OLD)["incident"]

        self.assertEqual(cron["timeline"], [
            {"at": fx.iso(fx.NOW - 3600), "event": "condition_started"},
            {"at": fx.iso(fx.NOW - 3000), "event": "recovered"},
        ])
        self.assertEqual((old["source"], old["severity"], old["condition"]), ("history", "WARNING", "recovered"))

    def test_unknown_and_malformed_incident_ids(self):
        self.assertEqual(self.error(self.view.incident, "e" * 32), (404, "not_found"))
        for bad in ("A" * 32, "a" * 31, "../open", ""):
            with self.subTest(incident_id=bad):
                self.assertEqual(self.error(self.view.incident, bad), (400, "invalid_request"))

    def test_incidents_never_expose_alerting_settings(self):
        (self.state / "alerts" / "state.json").write_text('{"token":"123:SECRET"}')
        text = json.dumps(self.view.incidents(condition="all")) + json.dumps(self.view.incident(fx.INCIDENT_DISK))

        self.assertNotIn("SECRET", text)
        self.assertNotIn("key", json.loads(json.dumps(self.view.incident(fx.INCIDENT_DISK)))["incident"])

    def test_projections_write_nothing(self):
        before = {str(p): p.stat().st_mtime_ns for p in self.state.rglob("*")}
        self.view.agents()
        self.view.agent(fx.ONLINE)
        self.view.incidents(condition="all")
        self.view.incident(fx.INCIDENT_OLD)
        after = {str(p): p.stat().st_mtime_ns for p in self.state.rglob("*")}

        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
