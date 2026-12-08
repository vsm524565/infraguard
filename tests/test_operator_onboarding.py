"""Onboarding operator actions, configuration and credential handling."""
import json
import io
import hashlib
from contextlib import redirect_stdout
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'master'))
import enrollment_sessions as sessions
import operator_onboarding as onboarding
import infraguard_operator as cli


class OnboardingTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'alerts' / 'audit').mkdir(parents=True)
        (self.root / 'registry').mkdir()
        self.config = self.root / 'onboarding.conf'
        self.values = {'AGENT_ENDPOINT': 'https://master.example:8444',
                       'AGENT_PACKAGE_URL': 'https://packages.example/releases',
                       'AGENT_VERSION': '0.3.14', 'AGENT_ARCHIVE_SHA256': 'a' * 64,
                       'AGENT_BOOTSTRAP_SHA256': 'b' * 64, 'AGENT_MASTER_PIN_SHA256': 'YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE='}
        self.write_config()
        for key, value in {'CONFIG_PATH': self.config, 'CONFIG_OWNER_UID': os.getuid()}.items():
            p = patch.object(onboarding, key, value)
            p.start()
            self.addCleanup(p.stop)
        self.data = {'os': 'ubuntu', 'time_sync': 'existing', 'replace': False}

    def write_config(self):
        self.config.write_text(''.join(f'{key}={value}\n' for key, value in self.values.items()))
        self.config.chmod(0o644)

    def test_create_token_once_get_and_cancel(self):
        status, body = onboarding.create(self.root, os.getuid(), self.data)
        self.assertEqual(status, 201)
        token, sid = body['token'], body['session_id']
        self.assertNotIn(token, body['install']['command'])
        self.assertIn('INFRAGUARD_MASTER_CA_FILE=/etc/infraguard-bootstrap/master-ca.pem', body['install']['command'])
        self.assertIn('INFRAGUARD_MASTER_PIN_SHA256=', body['install']['command'])
        self.assertEqual(subprocess.run(['bash', '-n'], input=body['install']['command'], text=True).returncode, 0)
        status, view = onboarding.get(self.root, sid)
        self.assertEqual((status, view['state']), (200, 'issued'))
        self.assertEqual(view['os'], 'ubuntu')
        self.assertNotIn(token, json.dumps(view))
        self.assertNotIn(token, (self.root / 'alerts/audit/onboarding-actions.jsonl').read_text())
        self.assertNotIn(token, ''.join(p.read_text() for p in (self.root / 'enrollment/sessions').glob('*')))
        self.assertEqual(onboarding.cancel(self.root, sid, os.getuid())[1]['state'], 'cancelled')
        self.assertEqual(onboarding.cancel(self.root, sid, os.getuid())[1]['state'], 'cancelled')

    def test_generated_command_verifies_bootstrap_and_passes_trust_arguments(self):
        bootstrap = self.root / 'bootstrap'
        bootstrap.write_text('#!/bin/sh\nexit 0\n')
        self.values['AGENT_BOOTSTRAP_SHA256'] = hashlib.sha256(bootstrap.read_bytes()).hexdigest()
        self.write_config()
        status, result = onboarding.create(self.root, os.getuid(), self.data)
        self.assertEqual(status, 201)
        bindir = self.root / 'bin'
        bindir.mkdir()
        curl = bindir / 'curl'
        curl.write_text('#!/bin/sh\ncp "$TEST_BOOTSTRAP" install-agent.sh\n')
        curl.chmod(0o755)
        sudo = bindir / 'sudo'
        sudo.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$TEST_ARGUMENTS\"\n")
        sudo.chmod(0o755)
        output = self.root / 'arguments'
        env = dict(os.environ, PATH=str(bindir) + ':' + os.environ['PATH'], TMPDIR=str(self.root),
                   TEST_BOOTSTRAP=str(bootstrap), TEST_ARGUMENTS=str(output))
        subprocess.run(['bash', '-c', result['install']['command']], env=env, check=True, capture_output=True)
        args = output.read_text().splitlines()
        self.assertIn('INFRAGUARD_MASTER_CA_FILE=/etc/infraguard-bootstrap/master-ca.pem', args)
        self.assertIn('INFRAGUARD_MASTER_PIN_SHA256=' + self.values['AGENT_MASTER_PIN_SHA256'], args)
        self.assertIn('INFRAGUARD_MASTER_ENDPOINT=' + self.values['AGENT_ENDPOINT'], args)
        self.assertNotIn(result['token'], '\n'.join(args))

    def test_active_replacement_and_claimed_refusal(self):
        _, first = onboarding.create(self.root, os.getuid(), self.data)
        self.assertEqual(onboarding.create(self.root, os.getuid(), self.data)[1]['error']['code'], 'session_active')
        replacement = dict(self.data, replace=True)
        status, second = onboarding.create(self.root, os.getuid(), replacement)
        self.assertEqual(status, 201)
        self.assertEqual(onboarding.get(self.root, first['session_id'])[1]['state'], 'replaced')
        store = sessions.SessionStore(self.root)
        with store.locked():
            record = next(r for r in store.records() if r['session_id'] == second['session_id'])
            record.update(state='claimed', claim={'agent_id': str(uuid4()), 'public_key_sha256': 'c' * 64,
                    'hostname': 'host', 'agent_version': '1', 'claimed_at': time.time()})
            store.write(record)
        self.assertEqual(onboarding.create(self.root, os.getuid(), replacement)[1]['error']['code'], 'session_claimed')
        self.assertEqual(onboarding.cancel(self.root, second['session_id'], os.getuid())[0], 409)
        self.assertEqual(onboarding.get(self.root, second['session_id'])[1]['claim']['key_fingerprint'], 'c' * 16)

    def test_invalid_bodies(self):
        for data in (b'{}', b'{"os":"ubuntu","os":"debian","time_sync":"existing","replace":false}',
                     b'{"os":"ubuntu","time_sync":"existing","replace":1}', b'[]', b'NaN', b'x' * 1025,
                     b'{"os":"ubuntu-99.04","time_sync":"existing","replace":false}'):
            with self.subTest(data=data[:30]):
                self.assertIsNotNone(onboarding.parse_body('application/json', data)[1])
        self.assertIsNone(onboarding.parse_body('application/json', json.dumps(self.data).encode())[1])
        self.assertIsNotNone(onboarding.parse_body('text/plain', b'{}', cancel=True)[1])

    def test_packaged_default_template_is_disabled(self):
        template = Path(__file__).resolve().parents[1] / 'master/onboarding.conf.example'
        with patch.object(onboarding, 'CONFIG_PATH', template):
            status, body = onboarding.create(self.root, 1, self.data)
        self.assertEqual((status, body['error']['code']), (503, 'onboarding_not_configured'))
        self.assertFalse((self.root / 'enrollment').exists())

    def test_hostile_or_untrusted_configuration_refused(self):
        for field, value in [('AGENT_ENDPOINT', 'http://master.example'), ('AGENT_ENDPOINT', 'https://master.example/wrong'),
                             ('AGENT_PACKAGE_URL', 'https://x/$(touch /tmp/x)'),
                             ('AGENT_PACKAGE_URL', 'https://user@host/path'),
                             ('AGENT_ARCHIVE_SHA256', 'a' * 63), ('AGENT_MASTER_PIN_SHA256', 'invalid')]:
            with self.subTest(field=field, value=value):
                original = self.values[field]
                self.values[field] = value
                self.write_config()
                self.assertEqual(onboarding.create(self.root, 1, self.data)[1]['error']['code'], 'onboarding_not_configured')
                self.values[field] = original
        self.write_config()
        self.config.chmod(0o666)
        self.assertEqual(onboarding.create(self.root, 1, self.data)[0], 503)
        self.assertFalse((self.root / 'enrollment').exists())

    def test_supported_message_endpoint_path(self):
        self.values['AGENT_ENDPOINT'] = 'https://master.example:8444/api/v1/messages'
        self.write_config()
        self.assertEqual(onboarding.create(self.root, 1, self.data)[0], 201)

    def test_cli_routes_and_reports_created_token(self):
        args = cli.parser().parse_args(['onboarding-create', '--os', 'ubuntu', '--time-sync', 'existing'])
        self.assertEqual(cli.target_for(args), '/api/v1/operator/onboarding/sessions')
        self.assertEqual(cli.body_for(args), self.data)
        output = io.StringIO()
        with patch.object(cli, 'request', return_value=(201, {'token': 'only-once', 'session_id': 'id'})), redirect_stdout(output):
            self.assertEqual(cli.main(['infraguard-operator', 'onboarding-create', '--os', 'ubuntu-26.04',
                                       '--time-sync', 'existing']), 0)
        self.assertIn('only-once', output.getvalue())
        cancel = cli.parser().parse_args(['onboarding-cancel', str(uuid4())])
        self.assertEqual(cli.body_for(cancel), {})
        self.assertTrue(cli.target_for(cancel).endswith('/cancel'))

    def test_legacy_create_inputs_record_canonical_family(self):
        for old, family in [('ubuntu-26.04', 'ubuntu'), ('debian-13', 'debian'), ('almalinux-10.2', 'almalinux')]:
            with self.subTest(old=old):
                payload = dict(self.data, os=old)
                data, failure = onboarding.parse_body('application/json', json.dumps(payload).encode())
                self.assertIsNone(failure)
                status, result = onboarding.create(self.root, 1, data)
                self.assertEqual(status, 201)
                session = result['session_id']
                record = self.root / 'enrollment/sessions' / (session + '.json')
                self.assertEqual(json.loads(record.read_text())['os'], family)
                self.assertEqual(onboarding.cancel(self.root, session, 1)[0], 200)

    def test_legacy_audit_intent_recovery_preserves_original_event(self):
        store = sessions.SessionStore(self.root)
        old_os = 'debian-13'
        with store.locked():
            record, _ = store.create(1, old_os, 'existing')
            intent = onboarding._new_intent('onboarding_create', 1, record['session_id'], old_os)
            onboarding._stage_intent(store, intent)
            self.assertEqual(onboarding.audit(self.root, intent), 'recorded')
        status, body = onboarding.get(self.root, record['session_id'])
        self.assertEqual((status, body['state'], body['os']), (200, 'issued', 'debian'))
        self.assertFalse((store.root / 'audit-intent').exists())
        self.assertEqual(onboarding.cancel(self.root, record['session_id'], 1)[0], 200)
        journal = self.root / 'alerts/audit/onboarding-actions.jsonl'
        created, cancelled = [json.loads(line) for line in journal.read_text().splitlines()]
        self.assertEqual(created, intent)
        self.assertEqual((cancelled['action'], cancelled['os']), ('onboarding_cancel', 'debian'))

    def test_uncertain_store_write_never_returns_token(self):
        with patch.object(sessions.SessionStore, 'write', side_effect=OSError('disk')):
            status, result = onboarding.create(self.root, os.getuid(), self.data)
        self.assertEqual(status, 503)
        self.assertNotIn('token', result)

    def test_failed_enrollment_audit_never_truncates_incident_journal(self):
        incident = self.root / 'alerts/audit/operator-actions.jsonl'
        incident.write_text('{"incident":"before"}\n')
        def fail_after_partial(fd, line):
            os.write(fd, line[:8])
            with incident.open('a') as output:
                output.write('{"incident":"concurrent"}\n')
            raise OSError('injected audit failure')
        with patch.object(onboarding.operator_actions, '_write_all', side_effect=fail_after_partial):
            self.assertEqual(onboarding.create(self.root, 1, self.data)[0], 503)
        self.assertEqual(incident.read_text(), '{"incident":"before"}\n{"incident":"concurrent"}\n')
        self.assertEqual((self.root / 'alerts/audit/onboarding-actions.jsonl').read_text(), '')

    def test_create_audit_failure_recovers_once_before_next_response(self):
        with patch.object(onboarding, 'audit', return_value='incomplete'):
            status, result = onboarding.create(self.root, 1, self.data)
        self.assertEqual(status, 503)
        self.assertNotIn('token', result)
        intent = json.loads((self.root / 'enrollment/audit-intent').read_text())
        status, body = onboarding.get(self.root, intent['session_id'])
        self.assertEqual((status, body['state']), (200, 'issued'))
        self.assertNotIn('token', json.dumps(body))
        journal = self.root / 'alerts/audit/onboarding-actions.jsonl'
        events = [json.loads(line) for line in journal.read_text().splitlines()]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['event_id'], intent['event_id'])
        self.assertFalse((self.root / 'enrollment/audit-intent').exists())
        self.assertEqual(onboarding.create(self.root, 1, self.data)[0], 409)

    def test_cancel_audit_failure_is_recovered_before_idempotent_success(self):
        _, created = onboarding.create(self.root, 1, self.data)
        with patch.object(onboarding, 'audit', return_value='incomplete'):
            self.assertEqual(onboarding.cancel(self.root, created['session_id'], 1)[0], 503)
        self.assertEqual(onboarding.cancel(self.root, created['session_id'], 1),
                         (200, {'api_version': '1', 'session_id': created['session_id'], 'state': 'cancelled'}))
        events = [json.loads(line) for line in (self.root / 'alerts/audit/onboarding-actions.jsonl').read_text().splitlines()]
        self.assertEqual([event['action'] for event in events], ['onboarding_create', 'onboarding_cancel'])

    def test_uncertain_intent_removal_does_not_duplicate_journal_event(self):
        original_remove = sessions._remove
        def fail_intent(path):
            if path.name == 'audit-intent':
                raise OSError('injected failure')
            return original_remove(path)
        with patch.object(sessions, '_remove', side_effect=fail_intent):
            self.assertEqual(onboarding.create(self.root, 1, self.data)[0], 503)
        intent = json.loads((self.root / 'enrollment/audit-intent').read_text())
        self.assertEqual(onboarding.get(self.root, intent['session_id'])[0], 200)
        events = [json.loads(line) for line in (self.root / 'alerts/audit/onboarding-actions.jsonl').read_text().splitlines()]
        self.assertEqual([event['event_id'] for event in events], [intent['event_id']])

    def test_partial_replacement_is_audited_after_recovery(self):
        _, first = onboarding.create(self.root, 1, self.data)
        original_write = sessions.SessionStore.write
        def fail_new_issued(store, record):
            if record['state'] == 'issued':
                raise OSError('crash before new session write')
            return original_write(store, record)
        with patch.object(sessions.SessionStore, 'write', new=fail_new_issued):
            self.assertEqual(onboarding.create(self.root, 1, dict(self.data, replace=True))[0], 503)
        self.assertEqual(onboarding.get(self.root, first['session_id'])[1]['state'], 'replaced')
        events = [json.loads(line) for line in (self.root / 'alerts/audit/onboarding-actions.jsonl').read_text().splitlines()]
        self.assertEqual([event['action'] for event in events], ['onboarding_create', 'onboarding_replace'])
        self.assertEqual(events[-1]['previous_session_id'], first['session_id'])

    def test_unknown_session_and_failed_audit_do_not_return_token(self):
        self.assertEqual(onboarding.get(self.root, 'garbage')[1]['error']['code'], 'unknown_session')
        with patch.object(onboarding, 'audit', return_value='incomplete'):
            status, result = onboarding.create(self.root, 1, self.data)
        self.assertEqual(status, 503)
        self.assertNotIn('token', result)


if __name__ == '__main__':
    unittest.main()
