"""Local operator onboarding actions. Never persist or log bearer tokens."""
import json
import base64
import binascii
import os
import re
import shlex
import stat
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import enrollment_sessions as sessions
import operator_actions
import operator_view
from onboarding_os import os_family

CONFIG_PATH = Path('/etc/infraguard-master/onboarding.conf')
CONFIG_OWNER_UID = 0
MAX_BODY_BYTES = 1024
TIME_MODES = frozenset(('chrony', 'existing'))
CONFIG_KEYS = frozenset(('AGENT_ENDPOINT', 'AGENT_PACKAGE_URL', 'AGENT_VERSION',
                         'AGENT_ARCHIVE_SHA256', 'AGENT_BOOTSTRAP_SHA256', 'AGENT_MASTER_PIN_SHA256'))


def error(status, code, message):
    return status, {'api_version': '1', 'error': {'code': code, 'message': message}}


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError('duplicate field')
        result[key] = value
    return result


def parse_body(content_type, body, cancel=False):
    media, _, params = (content_type or '').partition(';')
    if media.strip().lower() != 'application/json' or params.strip().lower() not in ('', 'charset=utf-8'):
        return None, error(415, 'unsupported_media_type', 'Send application/json.')
    if len(body) > MAX_BODY_BYTES:
        return None, error(413, 'invalid_request', 'Request body exceeds 1024 bytes.')
    try:
        data = json.loads(body.decode('utf-8'), object_pairs_hook=_pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError('invalid constant')))
    except (ValueError, UnicodeError):
        return None, error(400, 'invalid_request', 'Invalid JSON.')
    if cancel:
        valid = isinstance(data, dict) and not data
    else:
        valid = (isinstance(data, dict) and set(data) == {'os', 'time_sync', 'replace'}
                 and os_family(data['os']) is not None
                 and isinstance(data['time_sync'], str) and data['time_sync'] in TIME_MODES
                 and type(data['replace']) is bool)
    if not valid:
        return None, error(400, 'invalid_request', 'Invalid onboarding fields.')
    return data, None


def _url(value, https_only=False):
    # Restrict to an inert URL alphabet before shell quoting. Userinfo,
    # query, fragments and ambiguous path traversal are never accepted.
    if not re.fullmatch(r'[A-Za-z0-9:/._~%\[\]-]+', value, flags=re.ASCII):
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
        return (parsed.scheme in (('https',) if https_only else ('https', 'http'))
                and bool(parsed.hostname) and parsed.username is None and parsed.password is None
                and not parsed.query and not parsed.fragment and (port is None or 1 <= port <= 65535)
                and not any(part in ('.', '..') for part in parsed.path.split('/'))
                and '%' not in value)
    except ValueError:
        return False


def configuration():
    fd = os.open(CONFIG_PATH, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != CONFIG_OWNER_UID or info.st_mode & 0o022 or info.st_size > 8192:
            raise ValueError('untrusted configuration')
        with os.fdopen(fd, 'r', encoding='utf-8') as handle:
            fd = -1
            data = {}
            for line in handle:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                key, sep, value = line.partition('=')
                if not sep or key not in CONFIG_KEYS or key in data:
                    raise ValueError('invalid configuration')
                data[key] = value
    finally:
        if fd != -1:
            os.close(fd)
    if (set(data) != CONFIG_KEYS or not _url(data['AGENT_ENDPOINT'], True)
            or urlsplit(data['AGENT_ENDPOINT']).path not in ('', '/api/v1/messages')
            or not _url(data['AGENT_PACKAGE_URL'])):
        raise ValueError('invalid configuration')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', data['AGENT_VERSION']):
        raise ValueError('invalid version')
    for name in ('AGENT_ARCHIVE_SHA256', 'AGENT_BOOTSTRAP_SHA256'):
        if not re.fullmatch(r'[0-9a-f]{64}', data[name]):
            raise ValueError('invalid hash')
    try:
        pin = base64.b64decode(data['AGENT_MASTER_PIN_SHA256'], validate=True)
    except (ValueError, binascii.Error):
        raise ValueError('invalid public key pin') from None
    if len(pin) != 32 or base64.b64encode(pin).decode('ascii') != data['AGENT_MASTER_PIN_SHA256']:
        raise ValueError('invalid public key pin')
    return data


def install_info(config, mode):
    package = config['AGENT_PACKAGE_URL'].rstrip('/')
    q = shlex.quote
    command = ('cd "$(mktemp -d)" && curl -fsS -o install-agent.sh ' + q(package + '/install-agent.sh')
               + " && printf '%s\\n' " + q(config['AGENT_BOOTSTRAP_SHA256'] + '  install-agent.sh')
               + ' | sha256sum --check --strict - && sudo AGENT_PACKAGE_URL=' + q(package)
               + ' AGENT_PACKAGE_SHA256=' + q(config['AGENT_ARCHIVE_SHA256'])
               + ' INFRAGUARD_MASTER_ENDPOINT=' + q(config['AGENT_ENDPOINT'])
               + ' INFRAGUARD_MASTER_CA_FILE=' + q('/etc/infraguard-bootstrap/master-ca.pem')
               + ' INFRAGUARD_MASTER_PIN_SHA256=' + q(config['AGENT_MASTER_PIN_SHA256'])
               + ' INFRAGUARD_TIME_SYNC=' + q(mode) + ' INFRAGUARD_ENROLL=prompt bash ./install-agent.sh')
    return {'command': command, 'package_url': package, 'agent_version': config['AGENT_VERSION'],
            'archive_sha256': config['AGENT_ARCHIVE_SHA256'], 'bootstrap_sha256': config['AGENT_BOOTSTRAP_SHA256'],
            'endpoint': config['AGENT_ENDPOINT'], 'ca_file': '/etc/infraguard-bootstrap/master-ca.pem',
            'master_pin_sha256': config['AGENT_MASTER_PIN_SHA256'],
            'side_effects': ['Before running, provision the trusted Master CA certificate at /etc/infraguard-bootstrap/master-ca.pem.', 'Installs and starts the InfraGuard Agent after enrollment.',
            'Configures chrony and may remove systemd-timesyncd.' if mode == 'chrony' else 'Uses existing time synchronization.']}


def _new_intent(action, uid, session_id, os_name, previous=None):
    return {'event_id': str(uuid4()), 'action': action, 'session_id': session_id,
            'previous_session_id': previous, 'uid': uid, 'os': os_name,
            'at': operator_view.iso(time.time())}


def _stage_intent(store, intent):
    sessions._write(store.root / 'audit-intent', json.dumps(intent, sort_keys=True) + '\n')


def audit(state, intent):
    # Enrollment lock serializes this dedicated journal and its intent.
    directory = Path(state) / 'alerts' / 'audit'
    path = directory / 'onboarding-actions.jsonl'
    line = (json.dumps(intent, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
    try:
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o640)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError('audit is not a regular file')
            start = operator_actions._end_of_last_line(fd)
            os.lseek(fd, 0, os.SEEK_SET)
            with os.fdopen(os.dup(fd), 'r', encoding='utf-8') as reader:
                found = False
                for entry in reader:
                    try:
                        parsed = json.loads(entry)
                    except (ValueError, UnicodeError) as error:
                        raise OSError('invalid audit journal') from error
                    if not isinstance(parsed, dict):
                        raise OSError('invalid audit journal')
                    if parsed.get('event_id') == intent['event_id']:
                        if parsed != intent:
                            raise OSError('conflicting audit event')
                        found = True
            if not found:
                try:
                    operator_actions._write_all(fd, line)
                except OSError:
                    try:
                        os.ftruncate(fd, start)
                        os.fsync(fd)
                    except OSError:
                        pass
                    raise
            # Even an already present event may be the result of an earlier
            # uncertain sync: make the event and its directory durable again.
            os.fsync(fd)
        finally:
            os.close(fd)
        operator_actions.fsync_directory(directory)
        return 'recorded'
    except (OSError, UnicodeError):
        print(f"Onboarding audit unavailable: session={intent['session_id']} code=audit_incomplete",
              file=sys.stderr, flush=True)
        return 'incomplete'


def _finish_intent(state, store, records):
    path = store.root / 'audit-intent'
    try:
        intent = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return
    except (ValueError, UnicodeError) as error:
        raise OSError('Invalid audit intent') from error
    required = {'event_id', 'action', 'session_id', 'previous_session_id', 'uid', 'os', 'at'}
    if (not isinstance(intent, dict) or set(intent) != required
            or not sessions.valid_uuid(intent['event_id']) or not sessions.valid_uuid(intent['session_id'])
            or intent['action'] not in ('onboarding_create', 'onboarding_replace', 'onboarding_cancel')
            or type(intent['uid']) is not int or intent['uid'] < 0
            or os_family(intent['os']) is None
            or not isinstance(intent['at'], str)
            or (intent['previous_session_id'] is not None and not sessions.valid_uuid(intent['previous_session_id']))):
        raise OSError('Invalid audit intent')
    record = next((r for r in records if r['session_id'] == intent['session_id']), None)
    previous = next((r for r in records if r['session_id'] == intent['previous_session_id']), None)
    if intent['action'] == 'onboarding_cancel':
        committed = record is not None and record['state'] == 'cancelled'
    else:
        committed = record is not None or (previous is not None and previous['state'] == 'replaced'
                                            and previous.get('replaced_by') == intent['session_id'])
    if committed and audit(state, intent) != 'recorded':
        raise OSError('Onboarding audit unavailable')
    sessions._remove(path)


def _config():
    try:
        return configuration(), None
    except (OSError, ValueError, UnicodeError):
        return None, error(503, 'onboarding_not_configured', 'Onboarding configuration is unavailable or invalid.')


def create(state, uid, data):
    family = os_family(data['os'])
    if family is None:
        return error(400, 'invalid_request', 'Invalid onboarding fields.')
    config, failure = _config()
    if failure:
        return failure
    store = sessions.SessionStore(state)
    try:
        with store.locked():
            records = store.reconcile()
            _finish_intent(state, store, records)
            active = next((r for r in records if r['state'] in sessions.LIVE), None)
            if active and (not data['replace'] or active['state'] == 'claimed'):
                code = 'session_claimed' if data['replace'] and active['state'] == 'claimed' else 'session_active'
                return 409, {'api_version': '1', 'error': {'code': code, 'message': 'An onboarding session is active.',
                             'session_id': active['session_id'], 'expires_at': active['expires_at']}}
            session_id = str(uuid4())
            if any(r['session_id'] == session_id for r in records):
                raise OSError('Session identifier collision')
            intent = _new_intent('onboarding_replace' if active else 'onboarding_create', uid, session_id,
                                 family, active['session_id'] if active else None)
            _stage_intent(store, intent)
            record, token = store.create(uid, family, data['time_sync'], session_id=session_id)
            _finish_intent(state, store, store.records())
            return 201, {'api_version': '1', 'session_id': record['session_id'], 'token': token,
                         'expires_at': record['expires_at'], 'install': install_info(config, record['time_sync'])}
    except sessions.TooManySessions:
        return error(429, 'too_many_sessions', 'Session retention limit reached.')
    except (OSError, TimeoutError, ValueError):
        return error(503, 'state_unavailable', 'Enrollment state is unavailable.')


def get(state, session_id):
    if not sessions.valid_uuid(session_id):
        return error(404, 'unknown_session', 'Session not found.')
    store = sessions.SessionStore(state)
    try:
        with store.locked():
            records = store.reconcile()
            _finish_intent(state, store, records)
            record = next((r for r in records if r['session_id'] == session_id), None)
            if record is None:
                return error(404, 'unknown_session', 'Session not found.')
            config, failure = _config()
            if failure:
                return failure
            claim = record['claim']
            projected = None
            liveness = None
            if claim:
                projected = {'agent_id': claim['agent_id'], 'hostname': claim['hostname'],
                             'key_fingerprint': claim['public_key_sha256'][:16], 'claimed_at': claim['claimed_at']}
                try:
                    registry = operator_view.read_record(Path(state) / 'registry' / claim['agent_id'], claim['agent_id'])
                    if registry:
                        liveness = operator_view.OperatorView._liveness(registry)
                except (OSError, operator_view.ViewError):
                    liveness = 'unknown'
            heartbeat = record['first_heartbeat']
            return 200, {'api_version': '1', 'session_id': session_id, 'state': record['state'],
                'expires_at': record['expires_at'], 'os': os_family(record['os']), 'time_sync': record['time_sync'],
                'install': install_info(config, record['time_sync']) if record['time_sync'] in TIME_MODES else None, 'claim': projected,
                'enrolled_at': record['enrolled_at'], 'first_heartbeat_at': heartbeat['received_at'] if heartbeat else None,
                'liveness': liveness, 'failure': record['failure']}
    except (OSError, TimeoutError, ValueError):
        return error(503, 'state_unavailable', 'Enrollment state is unavailable.')


def cancel(state, session_id, uid):
    if not sessions.valid_uuid(session_id):
        return error(404, 'unknown_session', 'Session not found.')
    store = sessions.SessionStore(state)
    try:
        with store.locked():
            records = store.reconcile()
            _finish_intent(state, store, records)
            record = next((r for r in records if r['session_id'] == session_id), None)
            if record is None:
                return error(404, 'unknown_session', 'Session not found.')
            if record['state'] in ('claimed', 'enrolled', 'reporting'):
                return error(409, 'session_claimed', 'The session is already claimed.')
            if record['state'] == 'issued':
                family = os_family(record['os'])
                if family is None:
                    raise ValueError('Invalid session operating system')
                _stage_intent(store, _new_intent('onboarding_cancel', uid, session_id, family))
                record.update(state='cancelled', closed_at=time.time())
                store.write(record)
                sessions._remove(store.root / 'active')
                _finish_intent(state, store, store.records())
            return 200, {'api_version': '1', 'session_id': session_id, 'state': record['state']}
    except (OSError, TimeoutError, ValueError):
        return error(503, 'state_unavailable', 'Enrollment state is unavailable.')
