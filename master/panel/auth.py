#!/usr/bin/env python3
"""InfraGuard Master panel authentication: password hashes, server-side
sessions and login throttling. Standard library only, no I/O except the
credentials file helpers.

Design: docs/architecture/panel-authenticated-preview.md

    Password hash   scrypt, stored as "scrypt$<n>$<r>$<p>$<salt>$<hash>"
                    in a local credentials file (never plaintext config).
    Session         an opaque random token in a cookie; the server keeps
                    only its SHA-256, with idle and absolute expiry, in a
                    bounded in-memory store. A restart signs everyone out.
    CSRF            a random token per session, compared in constant time.
    Throttle        failed sign-ins per client address and in total, in a
                    sliding window, with bounded memory.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import threading
import time
from collections import OrderedDict, deque

# ----------------------------------------------------------------------
# Password hashes
# ----------------------------------------------------------------------

SCRYPT_N = 2 ** 15          # 32 MiB of memory per hash at r=8
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAXMEM = 64 * 1024 * 1024
SALT_BYTES = 16
KEY_BYTES = 32
MIN_PASSWORD = 12
MAX_PASSWORD = 1024         # characters; bounds the work done per attempt
USERNAME_RE = re.compile(r"[a-z_][a-z0-9_.-]{0,31}")


def _b64(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P):
    """A new scrypt hash string for `password` (str)."""
    if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise ValueError(f"the password must be {MIN_PASSWORD} to {MAX_PASSWORD} characters")
    salt = secrets.token_bytes(SALT_BYTES)
    key = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p,
                         maxmem=SCRYPT_MAXMEM, dklen=KEY_BYTES)
    return f"scrypt${n}${r}${p}${_b64(salt)}${_b64(key)}"


def parse_hash(text):
    """(n, r, p, salt, key) from a hash string, within safe bounds.
    Raises ValueError for anything else."""
    parts = text.split("$") if isinstance(text, str) else []
    if len(parts) != 6 or parts[0] != "scrypt":
        raise ValueError("not an scrypt password hash")
    try:
        n, r, p = (int(value) for value in parts[1:4])
        salt, key = _unb64(parts[4]), _unb64(parts[5])
    except (ValueError, TypeError):
        raise ValueError("malformed password hash") from None
    if not (2 ** 10 <= n <= 2 ** 20 and n & (n - 1) == 0 and 1 <= r <= 16 and 1 <= p <= 4
            and 128 * r * n <= SCRYPT_MAXMEM // 2 and len(salt) >= 16 and len(key) >= 16):
        raise ValueError("password hash parameters out of range")
    return n, r, p, salt, key


def verify_password(password, stored):
    """True when `password` matches the parsed hash `stored`. The work
    done does not depend on how much of the password is right."""
    n, r, p, salt, key = stored
    if not isinstance(password, str) or len(password) > MAX_PASSWORD:
        password = ""
    candidate = hashlib.scrypt(password.encode("utf-8", "replace"), salt=salt, n=n, r=r, p=p,
                               maxmem=SCRYPT_MAXMEM, dklen=len(key))
    return hmac.compare_digest(candidate, key)


# ----------------------------------------------------------------------
# Credentials file: {"username": "...", "password_hash": "scrypt$..."}
# ----------------------------------------------------------------------

def load_credentials(path):
    """(username, parsed hash). Refuses a file that others can read or
    anyone but its owner can change, and any plaintext password key."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{path}: not a regular file")
        if info.st_mode & 0o037:
            raise ValueError(f"{path}: must not be group-writable or accessible to others "
                             f"(mode {stat.S_IMODE(info.st_mode):04o})")
        with os.fdopen(os.dup(fd), "rb") as handle:
            raw = handle.read(8192)
    finally:
        os.close(fd)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or set(data) != {"username", "password_hash"}:
        raise ValueError(f"{path}: expected exactly username and password_hash")
    username = data["username"]
    if not isinstance(username, str) or not USERNAME_RE.fullmatch(username):
        raise ValueError(f"{path}: username is not valid")
    return username, parse_hash(data["password_hash"])


def write_credentials(path, username, password, **cost):
    """Hash `password` and write the credentials file atomically, mode 0600."""
    if not USERNAME_RE.fullmatch(username):
        raise ValueError("username must be 1-32 characters: a-z, 0-9, _ . - (lowercase)")
    data = json.dumps({"username": username, "password_hash": hash_password(password, **cost)},
                      indent=2) + "\n"
    directory = os.path.dirname(os.path.abspath(path))
    temp = os.path.join(directory, f".{os.path.basename(path)}.{secrets.token_hex(6)}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        raise


# ----------------------------------------------------------------------
# Sessions
# ----------------------------------------------------------------------

TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")      # secrets.token_urlsafe(32)


def _digest(token):
    return hashlib.sha256(token.encode("ascii")).digest()


class Session:
    __slots__ = ("username", "csrf", "created", "last_seen")

    def __init__(self, username, now):
        self.username = username
        self.csrf = secrets.token_urlsafe(32)
        self.created = self.last_seen = now

    def csrf_matches(self, value):
        return isinstance(value, str) and hmac.compare_digest(
            value.encode("ascii", "replace"), self.csrf.encode("ascii"))


class SessionStore:
    """Opaque server-side sessions. Only the SHA-256 of each token is kept.
    At most `max_sessions`: expired ones go first, then the least recently
    used. Thread-safe."""

    def __init__(self, max_sessions=32, idle_timeout=1800, lifetime=12 * 3600,
                 clock=time.monotonic):
        self.max_sessions = max_sessions
        self.idle_timeout = idle_timeout
        self.lifetime = lifetime
        self.clock = clock
        self._sessions = OrderedDict()
        self._lock = threading.Lock()

    def _expired(self, session, now):
        return (now - session.last_seen >= self.idle_timeout
                or now - session.created >= self.lifetime)

    def _prune(self, now):
        for key in [k for k, s in self._sessions.items() if self._expired(s, now)]:
            del self._sessions[key]

    def create(self, username, replacing=None):
        """(token, session) for a new sign-in. The session named by
        `replacing`, if any, ends: the identifier always changes at sign-in."""
        token = secrets.token_urlsafe(32)
        with self._lock:
            now = self.clock()
            if isinstance(replacing, str) and TOKEN_RE.fullmatch(replacing):
                self._sessions.pop(_digest(replacing), None)
            self._prune(now)
            while len(self._sessions) >= self.max_sessions:
                self._sessions.popitem(last=False)
            session = Session(username, now)
            self._sessions[_digest(token)] = session
        return token, session

    def get(self, token):
        """The live session for `token`, refreshed, or None."""
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
            return None
        key = _digest(token)
        with self._lock:
            session = self._sessions.get(key)
            if session is None:
                return None
            now = self.clock()
            if self._expired(session, now):
                del self._sessions[key]
                return None
            session.last_seen = now
            self._sessions.move_to_end(key)
            return session

    def revoke(self, token):
        if isinstance(token, str) and TOKEN_RE.fullmatch(token):
            with self._lock:
                self._sessions.pop(_digest(token), None)

    def __len__(self):
        with self._lock:
            return len(self._sessions)


# ----------------------------------------------------------------------
# Login throttling
# ----------------------------------------------------------------------

class LoginThrottle:
    """Failed sign-ins within `window` seconds: at most `per_client` from
    one client address and `overall` in total. Memory is bounded by
    `max_clients`; when full, the stalest client record is dropped (the
    overall limit still applies). Thread-safe."""

    def __init__(self, per_client=5, overall=30, window=300, max_clients=1024,
                 clock=time.monotonic):
        self.per_client = per_client
        self.overall = overall
        self.window = window
        self.max_clients = max_clients
        self.clock = clock
        self._clients = OrderedDict()
        self._all = deque(maxlen=overall)
        self._lock = threading.Lock()

    def _trim(self, times, now):
        while times and now - times[0] >= self.window:
            times.popleft()

    def retry_after(self, client):
        """Seconds until `client` may try again; 0 when allowed now."""
        with self._lock:
            now = self.clock()
            waits = []
            self._trim(self._all, now)
            if len(self._all) >= self.overall:
                waits.append(self._all[0] + self.window - now)
            times = self._clients.get(client)
            if times is not None:
                self._trim(times, now)
                if len(times) >= self.per_client:
                    waits.append(times[0] + self.window - now)
            return max(1, int(max(waits) + 0.999)) if waits else 0

    def failure(self, client):
        with self._lock:
            now = self.clock()
            self._all.append(now)
            times = self._clients.pop(client, None)
            if times is None:
                for key in [k for k, t in self._clients.items()
                            if not t or now - t[-1] >= self.window]:
                    del self._clients[key]
                while len(self._clients) >= self.max_clients:
                    self._clients.popitem(last=False)
                times = deque(maxlen=self.per_client)
            times.append(now)
            self._clients[client] = times

    def success(self, client):
        with self._lock:
            self._clients.pop(client, None)
