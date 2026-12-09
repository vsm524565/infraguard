#!/usr/bin/env python3
"""InfraGuard operator API (roadmap step 2, read-only slice).

HTTP/1.1 with JSON over a Master-local Unix socket, never a network
port: who may connect is decided by the socket file's owner, group and
mode (0660), and the kernel tells the server each caller's user ID
(SO_PEERCRED), which the write slice will record in audit entries.
The Agent receiver keeps its own listener; this is a separate process.

    GET /api/v1/operator/agents                  ?limit=&cursor=
    GET /api/v1/operator/agents/<agent-id>       ?changes=
    GET /api/v1/operator/incidents               ?condition=&limit=&cursor=
    GET /api/v1/operator/incidents/<incident-id>
    GET /api/v1/operator/domains                 ?limit=&cursor=
    GET /api/v1/operator/domains/<domain>
    GET /api/v1/operator/alerting/status         alerts/channel-status.json, projected
    GET /api/v1/operator/alerting/telegram       credentials state (no token) and latest test
    POST /api/v1/operator/alerting/telegram/{credentials,enabled,test,clear}
                                                  operator_alerting.py
    POST /api/v1/operator/incidents/<incident-id>/acknowledge
                                                  {"revision": "..."}
    POST /api/v1/operator/incidents/<incident-id>/close
                                                  {"revision": "...", "reason": "..."}
    POST /api/v1/operator/domains/setup/preview  {wizard draft}; saves nothing

Every other method and target is refused (405). Contract:
docs/architecture/operator-api.md; the preview: domain-setup-api.md.
"""

import errno
import fcntl
import json
import os
import re
import signal
import socket
import socketserver
import stat
import struct
import sys
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

import alert_status_view  # noqa: E402
import domain_bridge  # noqa: E402
import domain_setup  # noqa: E402
import operator_alerting  # noqa: E402
import operator_actions  # noqa: E402
import operator_onboarding  # noqa: E402
import operator_view  # noqa: E402
from operator_view import OperatorView, ViewError  # noqa: E402

DEFAULT_SOCKET = "/run/infraguard-operator/operator.sock"
PREFIX = "/api/v1/operator"
REQUEST_TIMEOUT = 10
MAX_TARGET_LENGTH = 2048
# A request body this API never uses is still read (and discarded) up to
# this size before answering, so the client can finish sending and then
# read the answer. Closing with unread data makes the client's send fail
# with a broken pipe (or its read with a reset) instead of seeing 405.
MAX_DISCARD_BYTES = 65536
# Total wall-clock budget for receiving that body, from the end of the
# headers. REQUEST_TIMEOUT is an inactivity timeout (per receive); this
# one bounds a client that keeps sending a byte at a time.
BODY_DEADLINE = 10.0
# One to five ASCII digits: anything longer is over MAX_DISCARD_BYTES
# without converting it.
CONTENT_LENGTH_RE = re.compile(r"[0-9]{1,5}")
QUERY_KEYS = {
    "agents": {"limit", "cursor"},
    "agent": {"changes"},
    "incidents": {"condition", "limit", "cursor"},
    "incident": set(),
    "domains": {"limit", "cursor"},
    "domain": set(),
    "alerting": set(),
}
BRIDGE_ROUTES = {"domains", "domain"}
ACTION_RE = re.compile(re.escape(PREFIX) + r"/incidents/([^/]+)/(acknowledge|close|silence)/?")
PREVIEW_RE = re.compile(re.escape(PREFIX) + r"/domains/setup/preview/?")
PREVIEW = "preview"
ONBOARD_CREATE = "onboarding_create"
ONBOARD_CANCEL = "onboarding_cancel"
ALERTING_RE = re.compile(re.escape(operator_alerting.PREFIX) + r"/(credentials|enabled|test|clear)/?")
ALERTING_ACTION = "alerting:"


def peer_uid(connection):
    """User ID of the process at the other end of a Unix socket."""
    try:
        data = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                     struct.calcsize("3i"))
        return struct.unpack("3i", data)[1]
    except (OSError, AttributeError):
        return None


PIN_FLAGS = os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC


def identity(info):
    """Which file a stat result describes: (device, inode).

    Only exact while the inode is pinned (see pin()). A stat snapshot of
    a file that may since have been removed proves nothing: the inode
    number can be given to the next file at once, and the change time
    can repeat too (coarse filesystem timestamps), so removal decisions
    never compare against a snapshot."""
    return info.st_dev, info.st_ino


def pin(path):
    """An O_PATH descriptor on the socket file at `path` (a symbolic link
    is opened as itself and refused). While it is open the inode stays
    allocated, even after the path is unlinked, so no other file can get
    its (device, inode): identity() of the pinned file is then exact.
    Raises FileNotFoundError when nothing is there, OSError when it is
    not a socket."""
    fd = os.open(path, PIN_FLAGS)
    try:
        if not stat.S_ISSOCK(os.fstat(fd).st_mode):
            raise OSError(f"{path} exists and is not a socket; not replacing it.")
    except BaseException:
        os.close(fd)
        raise
    return fd


def route(view, target):
    """(status, body) for a GET request target. Shared with the tests and
    the CLI's direct mode, so every path answers the same way."""
    if len(target) > MAX_TARGET_LENGTH:
        return error(414, "invalid_request", "Request target too long.")

    parts = urlsplit(target)
    path = parts.path.rstrip("/")
    try:
        query = parse_qs(parts.query, keep_blank_values=True, strict_parsing=bool(parts.query))
    except ValueError:
        return error(400, "invalid_request", "Query string is not valid.")

    segments = path[len(PREFIX):].strip("/").split("/") if path.startswith(PREFIX + "/") else []

    if len(segments) == 3 and segments[:2] == ["onboarding", "sessions"]:
        if query:
            return error(400, "invalid_request", "This endpoint takes no query parameters.")
        return operator_onboarding.get(view.state_dir, segments[2])
    if segments == ["alerting", "telegram"]:
        if query:
            return error(400, "invalid_request", "This endpoint takes no query parameters.")
        return operator_alerting.get(view.state_dir, view.now)
    if segments == ["agents"]:
        name, call = "agents", lambda q: view.agents(q.get("limit"), q.get("cursor"))
    elif len(segments) == 2 and segments[0] == "agents":
        name, call = "agent", lambda q: view.agent(segments[1], q.get("changes"))
    elif segments == ["incidents"]:
        name, call = "incidents", lambda q: view.incidents(q.get("condition"), q.get("limit"), q.get("cursor"))
    elif len(segments) == 2 and segments[0] == "incidents":
        name, call = "incident", lambda q: view.incident(segments[1])
    elif segments == ["domains"]:
        name, call = "domains", lambda q: domain_bridge.list_domains(
            view.state_dir, int(view.now), q.get("limit"), q.get("cursor"))
    elif len(segments) == 2 and segments[0] == "domains":
        name, call = "domain", lambda q: domain_bridge.get_domain(
            view.state_dir, segments[1], int(view.now))
    elif segments == ["alerting", "status"]:
        # Always 200: the file's condition is the "evidence" (runtime B2).
        name, call = "alerting", lambda q: alert_status_view.operator_body(
            view.state_dir, view.now)
    else:
        return error(404, "not_found", "No such operator endpoint.")

    unknown = set(query) - QUERY_KEYS[name]
    if unknown:
        return error(400, "invalid_request", f"Unknown parameter: {sorted(unknown)[0]}.")
    if any(len(values) != 1 for values in query.values()):
        return error(400, "invalid_request", "Each parameter may be given once.")

    params = {key: values[0] for key, values in query.items()}
    # Domain reads go through the domain bridge (its Bash backend owns the
    # domain rules), which answers in this API's shape, errors included.
    # The view's clock is passed on, so freshness is judged at one instant.
    if name in BRIDGE_ROUTES:
        return call(params)
    try:
        return 200, call(params)
    except ViewError as failure:
        return error(failure.status, failure.code, failure.message)


def json_media(content_type):
    """True for application/json, optionally with charset=utf-8: the
    rule operator_actions applies to incident actions."""
    media, _, params = (content_type or "").partition(";")
    return (media.strip().lower() == operator_actions.MEDIA_TYPE
            and params.strip().lower() in ("", "charset=utf-8"))


def preview(content_type, body):
    """(status, body) for a domain setup preview request body. A preview
    that ran answers 200 whether or not the draft is valid; its problems
    are in "errors", keyed by wizard step. Nothing is saved, no crontab
    is changed and nothing is sent (see domain_setup.preview)."""
    if not json_media(content_type):
        return error(415, "unsupported_media_type", "Send the body as application/json.")
    return 200, {"api_version": operator_view.API_VERSION, **domain_setup.preview_body(body)}


def error(status, code, message):
    return status, {"api_version": operator_view.API_VERSION,
                    "error": {"code": code, "message": message}}


def action_target(target):
    """For a POST target: (incident ID, action, None) for an incident
    action (acknowledge, close or silence), (None, PREVIEW, None) for the
    domain setup preview, (None, action, refusal) for a malformed one,
    (None, None, None) for any other path (refused with 405 by the
    caller). An over-long target is refused before matching."""
    if len(target) > MAX_TARGET_LENGTH:
        return None, None, error(414, "invalid_request", "Request target too long.")
    parts = urlsplit(target)
    if parts.path.rstrip("/") == PREFIX + "/onboarding/sessions":
        if parts.query:
            return None, ONBOARD_CREATE, error(400, "invalid_request", "This action takes no query parameters.")
        return None, ONBOARD_CREATE, None
    match = re.fullmatch(re.escape(PREFIX) + r"/onboarding/sessions/([^/]+)/cancel/?", parts.path)
    if match:
        if parts.query:
            return match.group(1), ONBOARD_CANCEL, error(400, "invalid_request", "This action takes no query parameters.")
        return match.group(1), ONBOARD_CANCEL, None
    match = ALERTING_RE.fullmatch(parts.path)
    if match:
        if parts.query:
            return None, ALERTING_ACTION + match.group(1), error(400, "invalid_request", "This action takes no query parameters.")
        return None, ALERTING_ACTION + match.group(1), None
    if PREVIEW_RE.fullmatch(parts.path):
        if parts.query:
            return None, PREVIEW, error(400, "invalid_request", "The preview takes no query parameters.")
        return None, PREVIEW, None
    match = ACTION_RE.fullmatch(parts.path)
    if match is None:
        return None, None, None
    action = match.group(2)
    if parts.query:
        return None, action, error(400, "invalid_request", "This action takes no query parameters.")
    if not operator_view.valid_incident_id(match.group(1)):
        return None, action, error(400, "invalid_request", "Incident ID must be 32 lowercase hex digits.")
    return match.group(1), action, None


class OperatorHandler(BaseHTTPRequestHandler):

    timeout = REQUEST_TIMEOUT
    server_version = "InfraGuardOperator/1"
    sys_version = ""

    def address_string(self):
        return f"uid={self.peer}"

    def setup(self):
        super().setup()
        self.peer = peer_uid(self.connection)
        # Kept for the write slice's audit records (and the tests).
        self.server.last_peer_uid = self.peer

    def log_request(self, code="-", size="-"):
        # Only failures are logged; reads are frequent and carry nothing
        # an operator would look for in the journal.
        try:
            if int(code) < 400:
                return
        except (TypeError, ValueError):
            pass
        super().log_request(code, size)

    def send_body(self, status, body):
        data = (json.dumps(body, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if status == 405:
            self.send_header("Allow", "GET")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def body_framing(self):
        """(length, None) for a body this server will read and discard, or
        (None, (status, message)) for framing it refuses.

        Accepted: no Content-Length and no Transfer-Encoding (no body), or
        exactly one Content-Length of one to five ASCII digits, at most
        MAX_DISCARD_BYTES, and no Transfer-Encoding. Refused, without
        reading: any Transfer-Encoding header (even empty), more than one
        Content-Length (even equal ones), a value that is not a decimal
        number, and a body over the cap. Digits are matched before
        conversion, so no length string reaches int() unchecked."""
        if self.headers.get_all("Transfer-Encoding") is not None:
            return None, (400, "Transfer-Encoding is not supported; send Content-Length.")
        lengths = self.headers.get_all("Content-Length")
        if lengths is None:
            return 0, None
        if len(lengths) != 1:
            return None, (400, "Content-Length must be given once.")
        value = lengths[0].strip()
        if not value.isascii() or not value.isdigit():
            return None, (400, "Content-Length is not a whole number.")
        if not CONTENT_LENGTH_RE.fullmatch(value) or int(value) > MAX_DISCARD_BYTES:
            return None, (413, f"Request body over {MAX_DISCARD_BYTES} bytes.")
        return int(value), None

    def drain_body(self, length, keep=None):
        """Read `length` body bytes within BODY_DEADLINE seconds in total,
        dropping them, or appending them to the list `keep`. Returns None
        when the whole body arrived, otherwise why not ("ended early",
        "too slow"). Each read is a read1(), at most one receive on the
        socket, and waits no longer than the budget left, so a client
        trickling bytes cannot extend the deadline."""
        deadline = time.monotonic() + BODY_DEADLINE
        remaining = length
        try:
            while remaining:
                left = deadline - time.monotonic()
                if left <= 0:
                    return "too slow"
                self.connection.settimeout(left)
                chunk = self.rfile.read1(min(remaining, 8192))
                if not chunk:
                    return "ended early"
                if keep is not None:
                    keep.append(chunk)
                remaining -= len(chunk)
        except (socket.timeout, TimeoutError):
            return "too slow"
        except OSError:
            return "ended early"
        finally:
            self.connection.settimeout(self.timeout)
        return None

    def accept_body(self):
        """Validate the framing and drain the body before anything is
        routed. True when the request may be answered normally. Refused
        framing gets its error and the connection is closed (a client
        still sending may then see a connection error). A body that ends
        early or takes too long gets no answer: the connection is closed
        and nothing is routed."""
        length, refusal = self.body_framing()
        if refusal is not None:
            self.close_connection = True
            self.send_body(*error(refusal[0], "invalid_request", refusal[1]))
            return False
        problem = self.drain_body(length) if length else None
        if problem is not None:
            self.close_connection = True
            self.log_error("request body %s; connection closed without an answer", problem)
            return False
        return True

    def do_GET(self):
        if not self.accept_body():
            return
        view = OperatorView(self.server.state_dir)
        self.send_body(*route(view, self.path))

    def refuse(self):
        if not self.accept_body():
            return
        self.close_connection = True
        self.send_body(*error(405, "method_not_allowed",
                              "Only GET, and POST to an incident's acknowledge, close or silence "
                              "action, the domain setup preview, onboarding or the Telegram "
                              "settings, are accepted."))

    def do_POST(self):
        incident_id, action, refusal = action_target(self.path)
        if action is None and refusal is None:
            return self.refuse()
        # The body is framed, bounded (per action) and read before any
        # answer, as for every request; then the connection is closed.
        if action == PREVIEW:
            limit = domain_setup.MAX_DRAFT_BYTES
        elif action in (ONBOARD_CREATE, ONBOARD_CANCEL):
            limit = operator_onboarding.MAX_BODY_BYTES
        elif (action or "").startswith(ALERTING_ACTION):
            limit = operator_alerting.MAX_BODY_BYTES
        else:
            limit = operator_actions.MAX_BODY_BYTES.get(action, operator_actions.MAX_ACTION_BYTES)
        length, framing = self.body_framing()
        self.close_connection = True
        if framing is None and length > limit:
            framing = (413, f"Request body over {limit} bytes.")
        if framing is not None:
            self.send_body(*error(framing[0], "invalid_request", framing[1]))
            return
        chunks = []
        problem = self.drain_body(length, keep=chunks) if length else None
        if problem is not None:
            self.log_error("request body %s; connection closed without an answer", problem)
            return
        if refusal is not None:
            self.send_body(*refusal)
            return
        if self.peer is None:
            self.send_body(*error(403, "forbidden", "The caller's user ID could not be verified."))
            return
        content_type, body = self.headers.get("Content-Type"), b"".join(chunks)
        if action == PREVIEW:
            self.send_body(*preview(content_type, body))
            return
        if (action or "").startswith(ALERTING_ACTION):
            kind = action[len(ALERTING_ACTION):]
            data, refusal = operator_alerting.parse_body(content_type, body, kind)
            if refusal:
                self.send_body(*refusal)
            else:
                self.send_body(*operator_alerting.act(self.server.state_dir, kind, data, self.peer))
            return
        if action in (ONBOARD_CREATE, ONBOARD_CANCEL):
            data, refusal = operator_onboarding.parse_body(content_type, body, cancel=action == ONBOARD_CANCEL)
            if refusal:
                self.send_body(*refusal)
            elif action == ONBOARD_CREATE:
                self.send_body(*operator_onboarding.create(self.server.state_dir, self.peer, data))
            else:
                self.send_body(*operator_onboarding.cancel(self.server.state_dir, incident_id, self.peer))
            return
        if action == "silence":
            parsed, refusal = operator_actions.parse_silence(content_type, body)
            if refusal is not None:
                self.send_body(*refusal)
                return
            revision, reason, minutes = parsed
            self.send_body(*operator_actions.silence(
                self.server.state_dir, incident_id, revision, reason, minutes, self.peer))
            return
        if action == "close":
            parsed, refusal = operator_actions.parse_close(content_type, body)
            if refusal is not None:
                self.send_body(*refusal)
                return
            revision, reason = parsed
            self.send_body(*operator_actions.close(
                self.server.state_dir, incident_id, revision, reason, self.peer))
            return
        revision, refusal = operator_actions.parse_acknowledge(content_type, body)
        if refusal is not None:
            self.send_body(*refusal)
            return
        self.send_body(*operator_actions.acknowledge(
            self.server.state_dir, incident_id, revision, self.peer))

    do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = refuse


class OperatorServer(socketserver.UnixStreamServer):
    """One request at a time, like the receiver; reads are small and
    bounded.

    The socket's whole lifecycle (reclaiming a stale socket, bind,
    listen, and removal on exit) happens while holding an exclusive
    flock on SOCKET.lock, kept for the server's lifetime. Instances
    therefore never overlap: a second one is refused before it looks at
    the socket, so it cannot mistake a socket that is bound but not yet
    listening for a stale one, or remove a socket between another
    instance's checks. The kernel releases the lock when a process
    dies, even by SIGKILL, so a crash never blocks the next start. The
    lock file itself is never deleted (deleting it would let two
    instances lock two different files)."""

    allow_reuse_address = False

    def __init__(self, socket_path, state_dir, mode=0o660):
        self.state_dir = state_dir
        self.socket_path = Path(socket_path)
        self.lock_path = Path(f"{socket_path}.lock")
        self.socket_identity = None  # identity() of the socket this server created
        self._socket_pin = None      # pin() of that socket, held for the server's lifetime
        self._lock_fd = self._acquire_lock()
        try:
            self._replace_stale_socket()
            old_umask = os.umask(0o177)  # the socket never exists with wider permissions
            try:
                super().__init__(str(self.socket_path), OperatorHandler)
            finally:
                os.umask(old_umask)
            # Still under the lifetime lock, so this is the socket just bound.
            self._socket_pin = pin(self.socket_path)
            os.chmod(self.socket_path, mode)
            self.socket_identity = identity(os.fstat(self._socket_pin))
        except BaseException:
            self._abandon()
            raise

    # A client that hangs up before reading the whole answer (for
    # example one that reads the status line and exits) is not a server
    # fault: log one line instead of a traceback. Every other exception
    # keeps socketserver's full traceback.
    CLIENT_HANGUPS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)

    def handle_error(self, request, client_address):
        failure = sys.exc_info()[1]
        if isinstance(failure, self.CLIENT_HANGUPS):
            sys.stderr.write("operator API: client closed the connection before the "
                             f"answer was complete ({type(failure).__name__})\n")
            return
        super().handle_error(request, client_address)

    def _acquire_lock(self):
        """The lifetime lock, or OSError when another instance holds it.
        O_NOFOLLOW: a symbolic link at the lock path is refused."""
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise OSError(f"Another operator API is already running on {self.socket_path} "
                          f"(it holds {self.lock_path}).") from None
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _abandon(self):
        """Undo a partial construction: close the listener (if bind got
        that far), remove the socket file only when it is provably the
        pinned one (never a replacement, and nothing when pinning itself
        failed: a leftover socket is reclaimed as stale by the next
        start), then close the pin and release the lock. Each step runs
        even if an earlier one fails."""
        try:
            listener = getattr(self, "socket", None)
            if listener is not None:
                listener.close()
        finally:
            try:
                if self._socket_pin is not None:
                    self._unlink_if_same(self._socket_pin)
            finally:
                self._close_pin()
                self.socket_identity = None
                self._release_lock()

    def _close_pin(self):
        if self._socket_pin is not None:
            os.close(self._socket_pin)
            self._socket_pin = None

    def _release_lock(self):
        if self._lock_fd is not None:
            os.close(self._lock_fd)  # closing the descriptor releases the flock
            self._lock_fd = None

    def _replace_stale_socket(self):
        """Remove a socket only when it is demonstrably stale.

        Called while holding the lifetime lock, so no cooperating instance
        is starting or stopping. The probe still guards against a listener
        that does not take the lock (for example an older version).

        Stale means the kernel refused the connection (ECONNREFUSED: the
        file exists and nobody listens). Any other failure, such as no
        permission to connect or a full backlog (EAGAIN), says nothing
        about whether a server is still listening, so starting is refused
        and the path is left alone. Any file that is not a socket is never
        deleted. The socket is pinned before the probe, so only that file
        can be removed, never one that replaced it meanwhile."""
        try:
            pinned = pin(self.socket_path)
        except FileNotFoundError:
            return
        try:
            self._probe_and_reclaim(pinned)
        finally:
            os.close(pinned)

    def _probe_and_reclaim(self, pinned):
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(2)
        try:
            probe.connect(str(self.socket_path))
        except FileNotFoundError:
            return  # removed between lstat and connect
        except OSError as failure:
            if failure.errno != errno.ECONNREFUSED:
                raise OSError(f"Cannot tell whether {self.socket_path} is still in use "
                              f"({failure.strerror or failure}); not replacing it.") from failure
            self._unlink_if_same(pinned)
            return
        finally:
            probe.close()
        raise OSError(f"Another operator API is already listening on {self.socket_path}.")

    def _unlink_if_same(self, pinned):
        """Unlink the socket path only if it is still the socket that the
        descriptor `pinned` (from pin()) holds, so a replacement created
        meanwhile is never removed. A stat snapshot is refused: it cannot
        tell a replacement that reused the inode number from the original.

        Linux cannot unlink by inode, so a few instructions separate this
        lstat from the unlink. Cooperating instances never run then (the
        lifetime lock); only a process that ignores the lock and can write
        the socket's directory could swap the file in that window."""
        if isinstance(pinned, bool) or not isinstance(pinned, int):
            raise TypeError("_unlink_if_same needs a pinned descriptor, not a stat snapshot")
        expected = identity(os.fstat(pinned))
        try:
            current = os.lstat(self.socket_path)
        except FileNotFoundError:
            return
        if stat.S_ISSOCK(current.st_mode) and identity(current) == expected:
            os.unlink(self.socket_path)

    def server_close(self):
        """Close the listener and remove the socket file, then release the
        lifetime lock. Only the socket this server created is removed: if
        something else has replaced it, that file stays."""
        super().server_close()
        try:
            if self._socket_pin is not None:
                self._unlink_if_same(self._socket_pin)
        finally:
            self._close_pin()
            self.socket_identity = None
            self._release_lock()


def main(argv):
    if len(argv) != 1:
        print("Usage: operator_api.py (settings come from the environment and master.conf)",
              file=sys.stderr)
        return 2

    import receiver  # noqa: E402  (state directory from master.conf)

    socket_path = os.environ.get("INFRAGUARD_OPERATOR_SOCKET", DEFAULT_SOCKET)
    try:
        with operator_onboarding.sessions.SessionStore(receiver.MASTER_STATE_DIR).locked() as store:
            records = store.reconcile()
            operator_onboarding._finish_intent(receiver.MASTER_STATE_DIR, store, records)
        server = OperatorServer(socket_path, receiver.MASTER_STATE_DIR)
    except (OSError, TimeoutError) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 1

    # systemd stops services with SIGTERM: turn it into a normal exit so
    # the socket file is removed, as on Ctrl-C.
    def stop(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)

    print(f"InfraGuard operator API listening on {socket_path}", flush=True)
    try:
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
