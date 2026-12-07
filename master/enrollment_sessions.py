"""Durable, lock-protected enrollment sessions.

All public operations on records require the caller to hold ``locked``. Registry
records are atomically published by the receiver and are only read here.
"""
import fcntl
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
from contextlib import contextmanager
from uuid import UUID, uuid4

LIVE = frozenset(('issued', 'claimed'))
STATES = LIVE | frozenset(('enrolled', 'reporting', 'expired', 'cancelled', 'replaced', 'failed'))


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def valid_uuid(value):
    try:
        parsed = UUID(value)
        return str(parsed) == value and parsed.version == 4
    except (ValueError, TypeError, AttributeError):
        return False


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path, data):
    fd, name = tempfile.mkstemp(prefix='.session-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        _sync_dir(path.parent)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def _remove(path):
    try:
        path.unlink()
    except FileNotFoundError:
        return
    _sync_dir(path.parent)


class TooManySessions(Exception):
    pass


class SessionStore:
    def __init__(self, state_dir, registry_dir=None):
        self.root = Path(state_dir) / 'enrollment'
        self.sessions = self.root / 'sessions'
        self.registry = Path(registry_dir) if registry_dir is not None else Path(state_dir) / 'registry'

    @contextmanager
    def locked(self, timeout=10):
        self.root.mkdir(mode=0o750, parents=True, exist_ok=True)
        # Sync parent entries even if a previous creator crashed after mkdir.
        _sync_dir(self.root.parent)
        self.sessions.mkdir(mode=0o700, exist_ok=True)
        _sync_dir(self.root)
        fd = os.open(self.root / 'lock', os.O_RDWR | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Enrollment lock timeout')
                    time.sleep(0.05)
            yield self
        finally:
            os.close(fd)

    def write(self, record):
        if not valid_uuid(record.get('session_id')):
            raise ValueError('Invalid session id')
        _write(self.sessions / (record['session_id'] + '.json'), json.dumps(record, sort_keys=True) + '\n')

    def _valid(self, record, session_id):
        fields = {'schema', 'session_id', 'state', 'created_at', 'expires_at',
                  'created_by_uid', 'os', 'time_sync', 'token_sha256', 'claim',
                  'enrolled_at', 'replay_until', 'first_heartbeat', 'failure',
                  'closed_at', 'replaced_by'}
        def number(value):
            return type(value) in (int, float) and math.isfinite(value)
        def hash_value(value):
            return (isinstance(value, str) and len(value) == 64
                    and all(c in '0123456789abcdef' for c in value))
        if not isinstance(record, dict) or not fields.issubset(record):
            return False
        if type(record['schema']) is not int or record['schema'] != 1 or record['session_id'] != session_id:
            return False
        if not isinstance(record['state'], str) or record['state'] not in STATES or not number(record['created_at']) or not number(record['expires_at']):
            return False
        if not hash_value(record['token_sha256']):
            return False
        if record['created_by_uid'] is not None and (type(record['created_by_uid']) is not int or record['created_by_uid'] < 0):
            return False
        for field in ('os', 'time_sync'):
            if record[field] is not None and not isinstance(record[field], str):
                return False
        for field in ('closed_at', 'replay_until', 'enrolled_at'):
            if record[field] is not None and not number(record[field]):
                return False
        if record['replaced_by'] is not None and not valid_uuid(record['replaced_by']):
            return False
        claim = record['claim']
        if claim is not None:
            if (not isinstance(claim, dict) or not valid_uuid(claim.get('agent_id'))
                    or not hash_value(claim.get('public_key_sha256'))
                    or not isinstance(claim.get('hostname'), str)
                    or not isinstance(claim.get('agent_version'), str)
                    or not number(claim.get('claimed_at'))):
                return False
        if record['state'] in ('claimed', 'enrolled', 'reporting') and claim is None:
            return False
        if record['state'] == 'issued' and claim is not None:
            return False
        if record['state'] in ('enrolled', 'reporting') and (record['replay_until'] is None or record['enrolled_at'] is None):
            return False
        failure = record['failure']
        if failure is not None and (not isinstance(failure, dict) or not isinstance(failure.get('code'), str) or not number(failure.get('at'))):
            return False
        heartbeat = record['first_heartbeat']
        if heartbeat is not None and (not isinstance(heartbeat, dict) or not isinstance(heartbeat.get('received_at'), str)
                                      or not isinstance(heartbeat.get('message_timestamp'), str)):
            return False
        return True

    def records(self):
        records = []
        for path in sorted(self.sessions.glob('*.json')):
            session_id = path.name[:-5]
            if not valid_uuid(session_id):
                continue
            try:
                record = json.loads(path.read_text(encoding='utf-8'))
                if not self._valid(record, session_id):
                    raise ValueError('invalid schema')
            except (OSError, UnicodeError, ValueError):
                print(f"Enrollment session corrupt: session={session_id} agent=unknown code=corrupt", file=sys.stderr, flush=True)
                # Retain a harmless tombstone without copying corrupt contents.
                now = time.time()
                record = dict(schema=1, session_id=session_id, state='failed', created_at=now,
                              expires_at=now, token_sha256='0' * 64, claim=None,
                              enrolled_at=None, replay_until=None, first_heartbeat=None,
                              failure={'code': 'corrupt', 'at': now}, closed_at=now,
                              replaced_by=None, created_by_uid=None, os=None, time_sync=None)
                self.write(record)
            records.append(record)
        return records

    def matching_registry(self, record):
        claim = record.get('claim') or {}
        agent_id = claim.get('agent_id')
        if not valid_uuid(agent_id):
            raise OSError('Invalid claimed identity')
        if not self.registry.is_dir():
            raise OSError('Registry directory unavailable')
        try:
            raw = (self.registry / agent_id).read_text(encoding='utf-8')
        except FileNotFoundError:
            if not self.registry.is_dir():
                raise OSError('Registry directory unavailable')
            return False
        except UnicodeError as error:
            raise OSError('Unreadable registry record') from error
        try:
            data = json.loads(raw)
        except (UnicodeError, ValueError) as error:
            raise OSError('Unreadable registry record') from error
        if (not isinstance(data, dict) or data.get('agent_id') != agent_id
                or not isinstance(data.get('public_key'), str)):
            raise OSError('Invalid registry record')
        return (data.get('onboarding_session') == record['session_id']
                and hmac.compare_digest(digest(data['public_key']), claim['public_key_sha256']))

    def commit(self, record, now=None):
        now = time.time() if now is None else now
        record.update(state='enrolled', enrolled_at=now, replay_until=now + 3600, closed_at=now)
        self.write(record)
        _remove(self.root / 'active')

    def fail(self, record, code, now):
        record.update(state='failed', failure={'code': code, 'at': now}, closed_at=now)
        self.write(record)

    def reconcile(self, now=None):
        now = time.time() if now is None else now
        records = self.records()
        live = [r for r in records if r['state'] in LIVE]
        fence = self.root / 'conflict'
        missing = object()
        try:
            pending = json.loads(fence.read_text(encoding='utf-8'))
        except FileNotFoundError:
            pending = missing
        except (ValueError, UnicodeError) as error:
            raise OSError('Invalid enrollment conflict fence') from error
        if pending is not missing and (not isinstance(pending, list) or not pending
                                    or any(not valid_uuid(item) for item in pending)):
            raise OSError('Invalid enrollment conflict fence')
        if pending is missing and len(live) > 1:
            # The durable fence makes the conflict survive a crash between
            # individual record writes; never resolve one holder as usable.
            _write(fence, json.dumps([r['session_id'] for r in live]) + '\n')
            pending = [r['session_id'] for r in live]
        if pending is not missing:
            # While fenced, fail every surviving live record, including an
            # unexpected extra one. A corrupt or missing record cannot match
            # a credential; records() already replaces corrupt data safely.
            for record in live:
                self.fail(record, 'reconcile_conflict', now)
            _remove(fence)
        for record in records:
            if record['state'] == 'claimed' and self.matching_registry(record):
                # The receiver may have crashed after linking the registry
                # record but before syncing its directory. Sync it before
                # recording a durable enrollment, including during recovery.
                _sync_dir(self.registry)
                record.update(state='enrolled', enrolled_at=now, replay_until=now + 3600, closed_at=now)
                self.write(record)
            elif record['state'] == 'claimed' and now > record['expires_at']:
                self.fail(record, 'claim_incomplete', now)
            elif record['state'] == 'issued' and now > record['expires_at']:
                record.update(state='expired', closed_at=now)
                self.write(record)
        live = [r for r in records if r['state'] in LIVE]
        active = self.root / 'active'
        try:
            current = active.read_text(encoding='utf-8').strip()
        except FileNotFoundError:
            current = None
        except UnicodeError:
            current = ''
        if live:
            if current != live[0]['session_id']:
                _write(active, live[0]['session_id'] + '\n')
        elif current is not None:
            _remove(active)
        return records

    def create(self, uid, os_name, time_sync, now=None, session_id=None):
        now = time.time() if now is None else now
        records = self.reconcile(now)
        session_id = str(uuid4()) if session_id is None else session_id
        if not valid_uuid(session_id):
            raise ValueError('Invalid session id')
        if any(record['session_id'] == session_id for record in records):
            raise ValueError('Session id already exists')
        for record in records:
            if record['state'] in LIVE:
                record.update(state='replaced', closed_at=now, replaced_by=session_id)
                self.write(record)
        nonlive = [r for r in records if r['state'] not in LIVE]
        for record in list(nonlive):
            if now - (record.get('closed_at') or record['created_at']) >= 30 * 86400 and now > (record.get('replay_until') or 0):
                _remove(self.sessions / (record['session_id'] + '.json'))
                nonlive.remove(record)
        while len(nonlive) > 50:
            candidates = [r for r in nonlive if now > (r.get('replay_until') or 0)]
            if not candidates:
                raise TooManySessions()
            oldest = min(candidates, key=lambda r: r.get('closed_at') or r['created_at'])
            _remove(self.sessions / (oldest['session_id'] + '.json'))
            nonlive.remove(oldest)
        token = secrets.token_hex(32)
        record = dict(schema=1, session_id=session_id, state='issued', created_at=now,
                      expires_at=now + 600, created_by_uid=uid, os=os_name, time_sync=time_sync,
                      token_sha256=digest(token), claim=None, enrolled_at=None, replay_until=None,
                      first_heartbeat=None, failure=None, closed_at=None, replaced_by=None)
        self.write(record)
        _write(self.root / 'active', record['session_id'] + '\n')
        return record, token
