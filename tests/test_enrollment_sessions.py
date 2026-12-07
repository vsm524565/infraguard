"""Durability and fail-closed reconciliation of enrollment sessions."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'master'))
import enrollment_sessions as sessions


class SessionsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = sessions.SessionStore(self.root)

    def test_token_hash_replace_and_expire(self):
        with self.store.locked():
            first, token = self.store.create(1, 'ubuntu', 'existing', now=1000)
            second, token2 = self.store.create(1, 'debian', 'chrony', now=1001)
            records = self.store.reconcile(now=1002)
            self.assertEqual([r['state'] for r in records].count('replaced'), 1)
            self.assertEqual([r['state'] for r in records].count('issued'), 1)
            self.assertEqual((self.store.root / 'active').read_text().strip(), second['session_id'])
            self.assertNotIn(token, ''.join(p.read_text() for p in self.store.sessions.glob('*.json')))
            self.assertNotEqual(token, token2)
            records = self.store.reconcile(now=1602)
            self.assertIn('expired', [r['state'] for r in records])
            self.assertFalse((self.store.root / 'active').exists())

    def test_multiple_live_records_fail_closed(self):
        with self.store.locked():
            first, _ = self.store.create(1, 'ubuntu', 'existing', now=100)
            other = dict(first, session_id=str(__import__('uuid').uuid4()))
            self.store.write(other)
            records = self.store.reconcile(now=101)
            self.assertEqual([r['state'] for r in records].count('failed'), 2)
            self.assertTrue(all(r['failure']['code'] == 'reconcile_conflict' for r in records))
            self.assertFalse((self.store.root / 'active').exists())

    def test_interrupted_conflict_fails_every_live_record_after_restart(self):
        with self.store.locked():
            first, _ = self.store.create(1, 'ubuntu', 'existing', now=100)
            second = dict(first, session_id=str(__import__('uuid').uuid4()))
            self.store.write(second)
            write = self.store.write
            calls = []
            def fail_second(record):
                calls.append(record['session_id'])
                if len(calls) == 2:
                    raise OSError('interrupted second conflict write')
                write(record)
            with patch.object(self.store, 'write', side_effect=fail_second):
                with self.assertRaises(OSError):
                    self.store.reconcile(now=101)
            self.assertTrue((self.store.root / 'conflict').is_file())
        restarted = sessions.SessionStore(self.root)
        with restarted.locked():
            records = restarted.reconcile(now=102)
            self.assertEqual([r['state'] for r in records].count('failed'), 2)
            self.assertTrue(all(r['failure']['code'] == 'reconcile_conflict' for r in records))
            self.assertFalse((restarted.root / 'active').exists())
            self.assertFalse((restarted.root / 'conflict').exists())

    def test_corrupt_conflict_fence_blocks_reconciliation(self):
        with self.store.locked():
            self.store.create(1, 'ubuntu', 'existing', now=100)
            for value in ('not-json', 'null', '[]'):
                (self.store.root / 'conflict').write_text(value)
                with self.assertRaises(OSError):
                    self.store.reconcile(now=101)
                with self.assertRaises(OSError):
                    self.store.create(1, 'debian', 'existing', now=102)

    def test_corrupt_record_and_active_are_repaired_without_contents(self):
        with self.store.locked():
            record, _ = self.store.create(1, 'ubuntu', 'existing')
            path = self.store.sessions / (record['session_id'] + '.json')
            path.write_text('secret corrupt data')
            (self.store.root / 'active').write_bytes(b'\xff')
            records = self.store.reconcile()
            self.assertEqual(records[0]['failure']['code'], 'corrupt')
            self.assertNotIn('secret corrupt data', path.read_text())
            self.assertFalse((self.store.root / 'active').exists())

    def test_directory_fsync_failure_never_returns_token(self):
        with self.store.locked():
            with patch.object(sessions, '_sync_dir', side_effect=OSError('fsync')):
                with self.assertRaises(OSError):
                    self.store.create(1, 'ubuntu', 'existing')
            records = self.store.reconcile()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]['state'], 'issued')

    def test_replay_records_are_not_pruned(self):
        with self.store.locked():
            record, _ = self.store.create(1, 'ubuntu', 'existing', now=100)
            record.update(state='enrolled', claim={'agent_id': str(__import__('uuid').uuid4()), 'public_key_sha256': '1'*64, 'hostname': 'host', 'agent_version': '1', 'claimed_at': 100},
                          replay_until=2000, enrolled_at=101, closed_at=101)
            self.store.write(record)
            for _ in range(50):
                copy = dict(record, session_id=str(__import__('uuid').uuid4()))
                self.store.write(copy)
            with self.assertRaises(sessions.TooManySessions):
                self.store.create(1, 'ubuntu', 'existing', now=102)
            self.assertEqual(len(list(self.store.sessions.glob('*.json'))), 51)

    def test_replacement_interrupted_at_each_write_recovers(self):
        # Failure can leave an old, replaced record or a new orphaned live
        # record; reconciliation must never leave two usable sessions.
        for fail_at in (1, 2, 3):
            with self.subTest(fail_at=fail_at), tempfile.TemporaryDirectory() as root:
                store = sessions.SessionStore(root)
                with store.locked():
                    store.create(1, 'ubuntu', 'existing', now=100)
                    original = sessions._write
                    calls = []
                    def interrupt(path, data):
                        calls.append(path)
                        if len(calls) == fail_at:
                            raise OSError('interrupted')
                        original(path, data)
                    with patch.object(sessions, '_write', side_effect=interrupt):
                        with self.assertRaises(OSError):
                            store.create(1, 'debian', 'existing', now=101)
                    records = store.reconcile(now=102)
                    live = [r for r in records if r['state'] in sessions.LIVE]
                    self.assertLessEqual(len(live), 1)
                    active = store.root / 'active'
                    self.assertEqual(active.read_text().strip() if active.exists() else None,
                                     live[0]['session_id'] if live else None)

    def test_write_faults_propagate_at_each_durability_step(self):
        for point in ('mkstemp', 'fsync', 'replace', '_sync_dir'):
            with self.subTest(point=point), tempfile.TemporaryDirectory() as root:
                store = sessions.SessionStore(root)
                with store.locked():
                    target = sessions if point == '_sync_dir' else sessions.tempfile if point == 'mkstemp' else sessions.os
                    with patch.object(target, point, side_effect=OSError(point)):
                        with self.assertRaises(OSError):
                            store.create(1, 'ubuntu', 'existing')
                    self.assertLessEqual(len([r for r in store.reconcile() if r['state'] in sessions.LIVE]), 1)

    def test_dangling_and_stale_active_are_rebuilt(self):
        with self.store.locked():
            record, _ = self.store.create(1, 'ubuntu', 'existing')
            active = self.store.root / 'active'
            active.write_text(str(__import__('uuid').uuid4()))
            self.store.reconcile()
            self.assertEqual(active.read_text().strip(), record['session_id'])
            record['state'] = 'cancelled'
            record['closed_at'] = time.time()
            self.store.write(record)
            self.store.reconcile()
            self.assertFalse(active.exists())

    def test_malformed_schema_is_never_a_token_match(self):
        with self.store.locked():
            record, token = self.store.create(1, 'ubuntu', 'existing')
            path = self.store.sessions / (record['session_id'] + '.json')
            record['state'] = []
            path.write_text(json.dumps(record))
            result = self.store.reconcile()[0]
            self.assertEqual(result['failure']['code'], 'corrupt')
            self.assertNotEqual(result['token_sha256'], sessions.digest(token))


if __name__ == '__main__':
    unittest.main()
