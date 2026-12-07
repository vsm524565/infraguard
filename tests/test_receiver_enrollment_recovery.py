"""Enrollment recovery and replay are safe after ambiguous outcomes."""
import json
import fcntl
import os
import ssl
import subprocess
from http.client import HTTPConnection, HTTPSConnection
from http.server import HTTPServer
from contextlib import contextmanager
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'master'))
import receiver
import enrollment_sessions as sessions


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.registry = self.root / 'registry'
        self.registry.mkdir()
        for name, value in {'MASTER_STATE_DIR': str(self.root), 'REGISTRY_DIR': self.registry,
                            'REGISTRY_LOCK_FILE': self.root / 'registry.lock'}.items():
            p = patch.object(receiver, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.store = sessions.SessionStore(self.root)
        with self.store.locked():
            self.record, self.token = self.store.create(1, 'ubuntu', 'existing')
        self.agent = str(uuid4())
        self.message = {'agent_id': self.agent, 'timestamp': str(int(time.time())),
                        'payload': {'enrollment_token': self.token, 'public_key': 'public-key',
                                    'hostname': 'host', 'agent_version': '1'}}

    def test_success_and_lost_response_replay(self):
        self.assertEqual(receiver.process_enrollment(self.message)[0], 200)
        original = (self.registry / self.agent).read_bytes()
        status, body = receiver.process_enrollment(self.message)
        self.assertEqual((status, body['replayed']), (200, True))
        self.assertEqual((self.registry / self.agent).read_bytes(), original)
        self.message['agent_id'] = str(uuid4())
        self.assertEqual(receiver.process_enrollment(self.message)[1]['code'], 'session_closed')

    def test_claim_before_register_recovers(self):
        with self.store.locked():
            self.record.update(state='claimed', claim={'agent_id': self.agent,
                'public_key_sha256': sessions.digest('public-key'), 'hostname': 'host',
                'agent_version': '1', 'claimed_at': time.time()})
            self.store.write(self.record)
        self.assertEqual(receiver.process_enrollment(self.message)[0], 200)

    def test_registry_publish_then_commit_failure_recovers(self):
        with patch.object(sessions.SessionStore, 'commit', side_effect=OSError('disk')):
            self.assertEqual(receiver.process_enrollment(self.message)[0], 503)
        self.assertTrue((self.registry / self.agent).exists())
        status, body = receiver.process_enrollment(self.message)
        self.assertEqual((status, body['replayed']), (200, True))

    def test_different_existing_identity_fails_without_overwrite(self):
        path = self.registry / self.agent
        original = {'agent_id': self.agent, 'public_key': 'other-key', 'original': True}
        path.write_text(json.dumps(original))
        status, body = receiver.process_enrollment(self.message)
        self.assertEqual((status, body['code']), (409, 'identity_exists'))
        self.assertEqual(json.loads(path.read_text()), original)

    def test_accepted_heartbeat_evidence(self):
        self.assertEqual(receiver.process_enrollment(self.message)[0], 200)
        timestamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        self.assertTrue(receiver.update_agent_heartbeat({'agent_id': self.agent, 'timestamp': timestamp})[0])
        with self.store.locked():
            record = self.store.reconcile()[0]
        self.assertEqual(record['state'], 'reporting')
        self.assertEqual(record['first_heartbeat']['message_timestamp'], timestamp)

    def test_claim_write_failure_never_publishes_registry(self):
        with patch.object(sessions.SessionStore, 'write', side_effect=OSError('disk')):
            self.assertEqual(receiver.process_enrollment(self.message)[0], 503)
        self.assertFalse((self.registry / self.agent).exists())
        self.assertEqual(receiver.process_enrollment(self.message)[0], 200)

    def test_uncertain_registry_directory_sync_never_commits_until_synced(self):
        original_sync = sessions._sync_dir
        def failing_sync(path):
            if path == self.registry:
                raise OSError('registry sync failed')
            original_sync(path)
        with patch.object(sessions, '_sync_dir', side_effect=failing_sync):
            self.assertEqual(receiver.process_enrollment(self.message)[0], 503)
            self.assertEqual(receiver.process_enrollment(self.message)[0], 503)
        status, body = receiver.process_enrollment(self.message)
        self.assertEqual((status, body['replayed']), (200, True))

    def test_active_removal_failure_yields_ambiguous_then_replay(self):
        original_remove = sessions._remove
        def fail_active(path):
            if path.name == 'active':
                raise OSError('directory failure')
            return original_remove(path)
        with patch.object(sessions, '_remove', side_effect=fail_active):
            self.assertEqual(receiver.process_enrollment(self.message)[0], 503)
        self.assertEqual(receiver.process_enrollment(self.message)[1]['replayed'], True)

    def test_expired_claim_with_registry_recovers_before_expiry_rejection(self):
        with self.store.locked():
            self.record.update(state='claimed', expires_at=time.time()-1,
                claim={'agent_id': self.agent, 'public_key_sha256': sessions.digest('public-key'),
                       'hostname': 'host', 'agent_version': '1', 'claimed_at': time.time()-2})
            self.store.write(self.record)
        (self.registry / self.agent).write_text(json.dumps({'agent_id': self.agent, 'public_key': 'public-key',
                                      'onboarding_session': self.record['session_id']}))
        self.assertEqual(receiver.process_enrollment(self.message)[0], 200)

    def test_expired_unfinished_claim_fails_closed(self):
        with self.store.locked():
            self.record.update(state='claimed', expires_at=time.time()-1,
                claim={'agent_id': self.agent, 'public_key_sha256': sessions.digest('public-key'),
                       'hostname': 'host', 'agent_version': '1', 'claimed_at': time.time()-2})
            self.store.write(self.record)
        self.assertEqual(receiver.process_enrollment(self.message)[1]['code'], 'session_failed')
        self.assertFalse((self.registry / self.agent).exists())

    def test_other_holder_cannot_take_claim(self):
        with self.store.locked():
            self.record.update(state='claimed', claim={'agent_id': self.agent,
                'public_key_sha256': sessions.digest('public-key'), 'hostname': 'host',
                'agent_version': '1', 'claimed_at': time.time()})
            self.store.write(self.record)
        self.message['agent_id'] = str(uuid4())
        self.assertEqual(receiver.process_enrollment(self.message)[1]['code'], 'session_claimed')
        self.assertFalse(list(self.registry.iterdir()))

    def test_expired_replay_and_pruned_session_do_not_change_registry(self):
        self.assertEqual(receiver.process_enrollment(self.message)[0], 200)
        path = self.registry / self.agent
        before = path.read_bytes()
        with self.store.locked():
            record = self.store.records()[0]
            record['replay_until'] = time.time()-1
            self.store.write(record)
        self.assertEqual(receiver.process_enrollment(self.message)[1]['code'], 'session_closed')
        with self.store.locked():
            (self.store.sessions / (record['session_id'] + '.json')).unlink()
        self.assertEqual(receiver.process_enrollment(self.message)[1]['code'], 'invalid_token')
        self.assertEqual(path.read_bytes(), before)

    def test_failed_heartbeat_store_does_not_affect_accepted_response(self):
        self.assertEqual(receiver.process_enrollment(self.message)[0], 200)
        timestamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        with patch.object(sessions.SessionStore, 'reconcile', side_effect=OSError('disk')):
            self.assertEqual(receiver.update_agent_heartbeat({'agent_id': self.agent, 'timestamp': timestamp}),
                             (True, 200, None))

    def test_enrollment_and_heartbeat_lock_order_under_interleaving(self):
        other = str(uuid4())
        (self.registry / other).write_text(json.dumps({'agent_id': other, 'public_key': 'other',
                'onboarding_session': self.record['session_id'], 'agent_status': 'offline'}))
        registry_held = threading.Event()
        enrollment_held = threading.Event()
        release_heartbeat = threading.Event()
        original_update = receiver._update_agent_heartbeat_locked
        original_locked = sessions.SessionStore.locked
        def blocked_update(message):
            registry_held.set()
            if not release_heartbeat.wait(3):
                raise AssertionError('test synchronization timed out')
            return original_update(message)
        @contextmanager
        def observed_lock(store, *args, **kwargs):
            with original_locked(store, *args, **kwargs):
                if threading.current_thread().name == 'test-enroll':
                    enrollment_held.set()
                yield store
        results = []
        timestamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        with patch.object(receiver, '_update_agent_heartbeat_locked', side_effect=blocked_update), \
             patch.object(sessions.SessionStore, 'locked', new=observed_lock):
            heartbeat = threading.Thread(target=lambda: results.append(receiver.update_agent_heartbeat(
                {'agent_id': other, 'timestamp': timestamp})), daemon=True)
            heartbeat.start()
            self.assertTrue(registry_held.wait(2))
            enroll = threading.Thread(target=lambda: results.append(receiver.process_enrollment(self.message)),
                                      name='test-enroll', daemon=True)
            enroll.start()
            try:
                self.assertTrue(enrollment_held.wait(2))
            finally:
                release_heartbeat.set()
            heartbeat.join(3)
            enroll.join(3)
        self.assertFalse(heartbeat.is_alive())
        self.assertFalse(enroll.is_alive())
        self.assertEqual(len(results), 2)
        self.assertTrue(any(result[0] is True for result in results))
        self.assertTrue(any(result[0] == 200 for result in results))

    def test_legacy_token_file_is_ignored(self):
        (self.store.root / 'token').write_text('token=legacy-secret\nexpires_at=9999999999\nconsumed=false\n')
        self.message['payload']['enrollment_token'] = 'legacy-secret'
        self.assertEqual(receiver.process_enrollment(self.message)[1]['code'], 'invalid_token')

    def test_corrupt_session_after_commit_preserves_registry(self):
        self.assertEqual(receiver.process_enrollment(self.message)[0], 200)
        path = self.registry / self.agent
        before = path.read_bytes()
        (self.store.sessions / (self.record['session_id'] + '.json')).write_text('{bad')
        self.assertEqual(receiver.process_enrollment(self.message)[1]['code'], 'invalid_token')
        self.assertEqual(path.read_bytes(), before)

    def test_first_heartbeat_only_once_and_rejected_heartbeat_does_not_change_it(self):
        self.assertEqual(receiver.process_enrollment(self.message)[0], 200)
        timestamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        message = {'agent_id': self.agent, 'timestamp': timestamp}
        self.assertTrue(receiver.update_agent_heartbeat(message)[0])
        with self.store.locked():
            first = self.store.records()[0]['first_heartbeat']
        self.assertEqual(receiver.update_agent_heartbeat(message)[1], 409)
        with self.store.locked():
            self.assertEqual(self.store.records()[0]['first_heartbeat'], first)

    def test_busy_enrollment_lock_does_not_fail_heartbeat(self):
        self.assertEqual(receiver.process_enrollment(self.message)[0], 200)
        fd = os.open(self.store.root / 'lock', os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            timestamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
            start = time.monotonic()
            result = receiver.update_agent_heartbeat({'agent_id': self.agent, 'timestamp': timestamp})
            self.assertEqual(result, (True, 200, None))
            self.assertLess(time.monotonic() - start, 2.5)
        finally:
            os.close(fd)

    def test_expired_claim_with_corrupt_or_unreadable_registry_remains_claimed(self):
        with self.store.locked():
            self.record.update(state='claimed', expires_at=time.time()-1,
                claim={'agent_id': self.agent, 'public_key_sha256': sessions.digest('public-key'),
                       'hostname': 'host', 'agent_version': '1', 'claimed_at': time.time()-2})
            self.store.write(self.record)
        path = self.registry / self.agent
        path.write_text('{bad')
        self.assertEqual(receiver.process_enrollment(self.message)[0], 503)
        self.assertEqual(json.loads((self.store.sessions / (self.record['session_id'] + '.json')).read_text())['state'], 'claimed')
        path.write_text(json.dumps({'agent_id': self.agent, 'public_key': 'public-key',
                                   'onboarding_session': self.record['session_id']}))
        original_read = Path.read_text
        def fail_registry(item, *args, **kwargs):
            if item == path:
                raise PermissionError('unreadable')
            return original_read(item, *args, **kwargs)
        with patch.object(Path, 'read_text', fail_registry):
            self.assertEqual(receiver.process_enrollment(self.message)[0], 503)
        self.assertEqual(json.loads((self.store.sessions / (self.record['session_id'] + '.json')).read_text())['state'], 'claimed')
        self.assertEqual(receiver.process_enrollment(self.message)[0], 200)

    def test_first_enrollment_initializes_fresh_missing_registry(self):
        self.registry.rmdir()
        self.assertEqual(receiver.process_enrollment(self.message)[0], 200)
        self.assertTrue((self.registry / self.agent).is_file())

    def test_uncertain_registry_mkdir_keeps_claim_unissued(self):
        self.registry.rmdir()
        # SessionStore also syncs the parent during lock setup, so inject at
        # the registry mkdir itself, after the enrollment lock is held.
        original_mkdir = Path.mkdir
        def uncertain_mkdir(path, *args, **kwargs):
            original_mkdir(path, *args, **kwargs)
            if path == self.registry:
                raise OSError('mkdir outcome uncertain')
        with patch.object(Path, 'mkdir', uncertain_mkdir):
            self.assertEqual(receiver.process_enrollment(self.message)[0], 503)
        path = self.store.sessions / (self.record['session_id'] + '.json')
        self.assertEqual(json.loads(path.read_text())['state'], 'issued')
        self.assertEqual(receiver.process_enrollment(self.message)[0], 200)

    def test_missing_committed_registry_never_returns_replay_success(self):
        self.assertEqual(receiver.process_enrollment(self.message)[0], 200)
        (self.registry / self.agent).unlink()
        self.registry.rmdir()
        self.assertEqual(receiver.process_enrollment(self.message)[0], 503)
        self.assertFalse(self.registry.exists())

    def test_missing_registry_after_claim_remains_uncertain(self):
        with self.store.locked():
            self.record.update(state='claimed', expires_at=time.time()-1,
                claim={'agent_id': self.agent, 'public_key_sha256': sessions.digest('public-key'),
                       'hostname': 'host', 'agent_version': '1', 'claimed_at': time.time()-2})
            self.store.write(self.record)
        self.registry.rmdir()
        self.assertEqual(receiver.process_enrollment(self.message)[0], 503)
        self.assertFalse(self.registry.exists())
        path = self.store.sessions / (self.record['session_id'] + '.json')
        self.assertEqual(json.loads(path.read_text())['state'], 'claimed')


class EnrollmentTransportTest(unittest.TestCase):
    def test_plain_listener_refuses_and_tls_listener_accepts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry = root / 'registry'
            registry.mkdir()
            cert, key = root / 'cert.pem', root / 'key.pem'
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                            '-keyout', str(key), '-out', str(cert), '-days', '1',
                            '-subj', '/CN=localhost'], check=True, capture_output=True)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            store = sessions.SessionStore(root)
            with store.locked():
                record, token = store.create(1, 'ubuntu', 'existing')
            message = {'protocol_version': '1', 'message_type': 'enrollment_request',
                       'message_id': str(uuid4()), 'agent_id': str(uuid4()), 'timestamp': str(int(time.time())),
                       'payload': {'enrollment_token': token, 'public_key': 'key',
                                   'hostname': 'host', 'agent_version': '1'}}
            state = {'MASTER_STATE_DIR': str(root), 'REGISTRY_DIR': registry,
                     'REGISTRY_LOCK_FILE': root / 'registry.lock'}
            with patch.multiple(receiver, **state), patch.object(receiver.InfraGuardHandler, 'log_message'):
                plain = HTTPServer(('127.0.0.1', 0), receiver.InfraGuardHandler)
                tls = receiver.tls_config.TLSHTTPServer(('127.0.0.1', 0), receiver.InfraGuardHandler, context)
                threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in (plain, tls)]
                for thread in threads:
                    thread.start()
                try:
                    body = json.dumps(message)
                    conn = HTTPConnection(*plain.server_address, timeout=5)
                    conn.request('POST', '/api/v1/enroll', body=body, headers={'Content-Type': 'application/json'})
                    response = conn.getresponse()
                    self.assertEqual((response.status, json.loads(response.read())['code']), (403, 'tls_required'))
                    conn.close()
                    self.assertEqual(json.loads((store.sessions / (record['session_id'] + '.json')).read_text())['state'], 'issued')
                    conn = HTTPConnection(*plain.server_address, timeout=5)
                    conn.request('GET', '/api/v1/health')
                    self.assertEqual(conn.getresponse().status, 200)
                    conn.close()
                    conn = HTTPSConnection(*tls.server_address, context=ssl._create_unverified_context(), timeout=5)
                    conn.request('POST', '/api/v1/enroll', body=body, headers={'Content-Type': 'application/json'})
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    response.read()
                    conn.close()
                finally:
                    for server in (plain, tls):
                        server.shutdown()
                        server.server_close()
                    for thread in threads:
                        thread.join(5)


if __name__ == '__main__':
    unittest.main()
