#!/usr/bin/env python3
"""InfraGuard Master panel web process: sign-in, the static panel, the
operator API gateway (reads plus the domain setup preview) and, when
enabled, the panel-local domain setup save, behind an authenticated
server-side session. Standard library only.

    app.py hash-password --credentials PATH [--username admin]
    app.py serve --config PATH

Design and threat model: docs/architecture/panel-authenticated-preview.md
and, for the save, docs/architecture/panel-domain-save.md.
The gateway (master/panel_gateway.py) is reached only after the session,
and its writes require the panel origin and session CSRF token.
This module is not packaged or installed yet.
"""

import argparse
import getpass
import hmac
import html
import ipaddress
import json
import socket
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import auth  # noqa: E402
import domain_notifications_api  # noqa: E402
import domain_import_api  # noqa: E402
import domain_writes  # noqa: E402
import isolation  # noqa: E402
import panel_gateway  # noqa: E402
import server_analysis_api  # noqa: E402

STATIC = HERE / "static"
COOKIE = "__Host-infraguard-session"
CSRF_HEADER = "X-CSRF-Token"
CSRF_META = '<meta name="infraguard-csrf" content="{}">'

REQUEST_TIMEOUT = 10.0      # each receive, and the TLS handshake
BODY_DEADLINE = 10.0        # a whole request body, however it is trickled
MAX_FORM_BYTES = 4096
MAX_CONNECTIONS = 32
LINGER_SECONDS = 2.0        # discarding an unread body before close
LINGER_BYTES = 64 * 1024

CONTENT_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}
SECURITY_HEADERS = [
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    # Not no-referrer: under it browsers send "Origin: null" on form
    # POSTs, which the exact-origin check rightly refuses. same-origin
    # keeps Origin on our own forms and sends nothing to other sites.
    ("Referrer-Policy", "same-origin"),
    # The panel's renderers set a few inline style attributes.
    ("Content-Security-Policy",
     "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
     "img-src 'self'; connect-src 'self'; form-action 'self'; "
     "frame-ancestors 'none'; base-uri 'none'"),
]
CONFIG_KEYS = {"origin", "credentials", "tls_cert", "tls_key"}
OPTIONAL_KEYS = {"listen": "127.0.0.1", "port": 8443,
                 "operator_socket": panel_gateway.DEFAULT_SOCKET,
                 "idle_timeout": 1800, "session_lifetime": 12 * 3600,
                 # Saving is off unless both trusted absolute paths are set.
                 "domain_config": None, "domain_state_dir": None}


class Timeout(TimeoutError):
    """The overall body deadline passed. An OSError, so the gateway's
    body reader treats it as a body that ended early."""


# ----------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------

def parse_origin(value, allow_http=False):
    """(origin, expected Host header) for the panel's canonical origin,
    written exactly as browsers send it: scheme://host[:port]."""
    if not isinstance(value, str):
        raise ValueError("origin must be text")
    parts = urlsplit(value)
    schemes = ("https", "http") if allow_http else ("https",)
    try:
        port = parts.port
    except ValueError:
        raise ValueError(f"origin {value!r}: port is not valid") from None
    if (parts.scheme not in schemes or not parts.hostname or parts.username or parts.password
            or parts.path or parts.query or parts.fragment
            or value != f"{parts.scheme}://{parts.netloc}" or parts.netloc != parts.netloc.lower()
            or port == {"https": 443, "http": 80}[parts.scheme]):
        raise ValueError(f"origin {value!r}: write it as https://host[:port], lowercase, "
                         "without a default port or path")
    return value, parts.netloc


def is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def load_config(path):
    """Settings from a JSON file. Unknown keys, including any password,
    are refused: the password hash lives in the credentials file."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    unknown = set(data) - CONFIG_KEYS - set(OPTIONAL_KEYS)
    if unknown:
        raise ValueError(f"{path}: unknown settings: {', '.join(sorted(unknown))}")
    missing = CONFIG_KEYS - set(data)
    if missing:
        raise ValueError(f"{path}: missing settings: {', '.join(sorted(missing))}")
    config = {**OPTIONAL_KEYS, **data}
    parse_origin(config["origin"])
    if not isinstance(config["port"], int) or not 1 <= config["port"] <= 65535:
        raise ValueError(f"{path}: port must be 1-65535")
    for key in ("idle_timeout", "session_lifetime"):
        if not isinstance(config[key], int) or config[key] < 60:
            raise ValueError(f"{path}: {key} must be a whole number of seconds, at least 60")
    try:
        domain_writes.check_paths(config["domain_config"], config["domain_state_dir"])
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from None
    return config


def tls_context(cert, key):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    return context


# ----------------------------------------------------------------------
# Application state
# ----------------------------------------------------------------------

def load_static():
    """{request path: (body, Content-Type)} for the panel's assets, read
    once. Only these paths are served; nothing is resolved per request."""
    files = {}
    for path in sorted(STATIC.iterdir()):
        if path.is_file() and path.suffix in CONTENT_TYPES:
            files["/" + path.name] = (path.read_bytes(), CONTENT_TYPES[path.suffix])
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in ('<meta charset="utf-8">', "</aside>"):
        if index.count(marker) != 1:
            raise ValueError(f"index.html: expected one {marker}")
    return files, index


class PanelApp:
    """Everything a request handler needs; no sockets of its own."""

    def __init__(self, origin, username, password_hash, gateway, sessions=None,
                 throttle=None, allow_http_origin=False, body_deadline=BODY_DEADLINE,
                 writer=None):
        self.origin, self.host = parse_origin(origin, allow_http=allow_http_origin)
        self.username = username
        self.password_hash = password_hash
        self.gateway = gateway
        self.gateway.origins = frozenset({self.origin})
        # Explicit None checks: an empty SessionStore is falsy (__len__),
        # and `or` would silently replace the caller's configured store.
        self.sessions = auth.SessionStore() if sessions is None else sessions
        self.throttle = auth.LoginThrottle() if throttle is None else throttle
        self.body_deadline = body_deadline
        # Saving stays disabled unless a configured writer is passed.
        self.writer = domain_writes.DomainWriter() if writer is None else writer
        self.static, self.index = load_static()

    def check_login(self, username, password):
        """Always does the full hash work, whatever the username."""
        password_ok = auth.verify_password(password, self.password_hash)
        name_ok = isinstance(username, str) and hmac.compare_digest(
            username.encode("utf-8", "replace"), self.username.encode("utf-8"))
        return password_ok and name_ok

    def index_page(self, session):
        token = html.escape(session.csrf, quote=True)
        logout = ('<form method="post" action="/logout" class="logout">'
                  f'<input type="hidden" name="csrf_token" value="{token}">'
                  f'<span>Signed in as {html.escape(session.username)}</span> '
                  '<button type="submit">Sign out</button></form>\n    </aside>')
        page = self.index.replace('<meta charset="utf-8">',
                                  '<meta charset="utf-8">\n  ' + CSRF_META.format(token))
        return page.replace("</aside>", logout).encode("utf-8")


LOGIN_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>InfraGuard Master panel · Sign in</title>
  <link rel="stylesheet" href="panel.css">
</head>
<body>
  <main id="main-content">
    <h1>Sign in</h1>
    {message}
    <form method="post" action="/login">
      <p><label for="username">Username</label>
        <input id="username" name="username" autocomplete="username" required maxlength="32"></p>
      <p><label for="password">Password</label>
        <input id="password" name="password" type="password" autocomplete="current-password"
               required maxlength="1024"></p>
      <p><button type="submit">Sign in</button></p>
    </form>
  </main>
</body>
</html>
"""


def login_page(message=""):
    text = f'<p role="alert">{html.escape(message)}</p>' if message else ""
    return LOGIN_PAGE.format(message=text).encode("utf-8")


# ----------------------------------------------------------------------
# HTTP handling
# ----------------------------------------------------------------------

class PanelHandler(BaseHTTPRequestHandler):
    """HTTP/1.0: one request per connection, so an unread body never
    reaches a following request."""

    server_version = "InfraGuardPanel"
    sys_version = ""
    timeout = REQUEST_TIMEOUT

    @property
    def app(self):
        return self.server.app

    def log_message(self, fmt, *args):
        sys.stderr.write(f"panel: {self.client_address[0]} {fmt % args}\n")

    def log_request(self, code="-", size="-"):
        path = getattr(self, "path", None)
        path = urlsplit(path).path[:200] if isinstance(path, str) else "-"
        self.log_message("%s %s %s", getattr(self, "command", None), path, code)

    def finish(self):
        """After a POST or other body-bearing request, stop sending and
        discard what the client is still sending, within LINGER_SECONDS and
        LINGER_BYTES. A refused body is never read for processing, but
        closing with it unread would reset the connection and could lose
        the answer before the browser reads it."""
        try:
            super().finish()
        finally:
            if getattr(self, "command", None) not in (None, "GET", "HEAD"):
                self.linger()

    def linger(self):
        try:
            self.connection.shutdown(socket.SHUT_WR)
            deadline, drained = time.monotonic() + LINGER_SECONDS, 0
            while drained < LINGER_BYTES:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.connection.settimeout(left)
                chunk = self.connection.recv(min(65536, LINGER_BYTES - drained))
                if not chunk:
                    break
                drained += len(chunk)
        except OSError:
            pass

    # -- responses ---------------------------------------------------------

    def respond(self, status, body=b"", content_type="text/html; charset=utf-8", headers=()):
        self.send_response(status)
        for name, value in SECURITY_HEADERS:
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json_error(self, status, code, message, headers=()):
        body = json.dumps(panel_gateway.error_body(code, message), sort_keys=True) + "\n"
        self.respond(status, body.encode("utf-8"), "application/json", headers)

    def redirect(self, location, cookie=None):
        headers = [("Location", location)]
        if cookie:
            headers.append(("Set-Cookie", cookie))
        self.respond(303, headers=headers)

    def session_cookie(self, token):
        return f"{COOKIE}={token}; Path=/; Secure; HttpOnly; SameSite=Strict"

    def cleared_cookie(self):
        return f"{COOKIE}=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Strict"

    # -- request facts -----------------------------------------------------

    def header_list(self, name):
        return self.headers.get_all(name) or []

    def cookie_token(self):
        """The session cookie's value when given exactly once."""
        values = []
        for header in self.header_list("Cookie"):
            for item in header.split(";"):
                name, _, value = item.strip().partition("=")
                if name == COOKIE:
                    values.append(value)
        return values[0] if len(values) == 1 else None

    def same_origin(self):
        """Origin is the canonical origin and Sec-Fetch-Site, when sent,
        is same-origin."""
        origin = self.header_list("Origin")
        site = self.header_list("Sec-Fetch-Site")
        return origin == [self.app.origin] and site in ([], ["same-origin"])

    def deadline_reader(self):
        """read(n) for the request body, bounded overall by the app's body
        deadline: each receive waits only for what is left of it, and
        read1 makes at most one receive per call."""
        deadline = time.monotonic() + self.app.body_deadline
        state = {"expired": False}

        def read(size):
            left = deadline - time.monotonic()
            if left <= 0:
                state["expired"] = True
                raise Timeout
            self.connection.settimeout(left)
            try:
                return self.rfile.read1(size)
            except TimeoutError:            # socket.timeout is TimeoutError
                state["expired"] = True
                raise

        return read, state

    def read_form(self):
        """{name: value} from a small urlencoded body, or None after
        answering the error itself."""
        lengths = self.header_list("Content-Length")
        types = [v.split(";")[0].strip().lower() for v in self.header_list("Content-Type")]
        value = lengths[0].strip() if len(lengths) == 1 else ""
        # ASCII first, as the gateway does: str.isdigit() alone admits
        # digits such as "²" that int() then refuses.
        if self.header_list("Transfer-Encoding") or len(lengths) != 1 \
                or not value.isascii() or not value.isdigit() or len(value) > 9:
            self.respond(400, b"Bad request.\n", "text/plain; charset=utf-8")
            return None
        length = int(value)
        if length > MAX_FORM_BYTES:
            self.respond(413, b"Request body too large.\n", "text/plain; charset=utf-8")
            return None
        if types != ["application/x-www-form-urlencoded"]:
            self.respond(415, b"Unsupported form encoding.\n", "text/plain; charset=utf-8")
            return None
        read, _ = self.deadline_reader()
        chunks, left = [], length
        try:
            while left:
                chunk = read(left)
                if not chunk:
                    raise ValueError
                chunks.append(chunk)
                left -= len(chunk)
            fields = parse_qs(b"".join(chunks).decode("utf-8"), keep_blank_values=True,
                              strict_parsing=bool(length), max_num_fields=4)
        except (Timeout, OSError):
            self.respond(408, b"Request timed out.\n", "text/plain; charset=utf-8")
            return None
        except ValueError:
            self.respond(400, b"Bad request.\n", "text/plain; charset=utf-8")
            return None
        if any(len(values) != 1 for values in fields.values()):
            self.respond(400, b"Bad request.\n", "text/plain; charset=utf-8")
            return None
        return {name: values[0] for name, values in fields.items()}

    # -- dispatch ----------------------------------------------------------

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (socket.timeout, TimeoutError, ConnectionError, ssl.SSLError):
            self.close_connection = True

    def dispatch(self):
        self.close_connection = True
        hosts = self.header_list("Host")
        if hosts != [self.app.host]:
            self.respond(400, b"Unknown host.\n", "text/plain; charset=utf-8")
            return
        path = urlsplit(self.path).path if self.path.startswith("/") else ""
        if path == "/login":
            return self.login()
        if path == "/logout":
            return self.logout()
        if path == "/panel.css" and self.command in ("GET", "HEAD"):
            return self.respond(200, *self.app.static[path])

        token = self.cookie_token()
        session = self.app.sessions.get(token)
        if domain_writes.is_panel_route(path):
            return self.panel_api(session)
        if path.startswith("/api/"):
            return self.api(session)
        if self.command not in ("GET", "HEAD"):
            return self.respond(405, b"Method not allowed.\n", "text/plain; charset=utf-8",
                                [("Allow", "GET, HEAD")])
        if session is None:
            cookie = self.cleared_cookie() if token is not None else None
            return self.redirect("/login", cookie)
        if path in ("/", "/index.html"):
            return self.respond(200, self.app.index_page(session))
        if path in self.app.static:
            return self.respond(200, *self.app.static[path])
        self.respond(404, b"Not found.\n", "text/plain; charset=utf-8")

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = dispatch

    # -- sign-in and sign-out ----------------------------------------------

    def login(self):
        if self.command in ("GET", "HEAD"):
            if self.app.sessions.get(self.cookie_token()) is not None:
                return self.redirect("/")
            return self.respond(200, login_page())
        if self.command != "POST":
            return self.respond(405, b"Method not allowed.\n", "text/plain; charset=utf-8",
                                [("Allow", "GET, HEAD, POST")])
        if not self.same_origin():
            return self.respond(403, b"Cross-origin sign-in refused.\n", "text/plain; charset=utf-8")
        client = self.client_address[0]
        wait = self.app.throttle.retry_after(client)
        if wait:
            self.log_message("login throttled")
            return self.respond(429, login_page("Too many attempts. Try again later."),
                                headers=[("Retry-After", str(wait))])
        form = self.read_form()
        if form is None:
            return
        if not self.app.check_login(form.get("username"), form.get("password")):
            self.app.throttle.failure(client)
            self.log_message("login failed")
            return self.respond(401, login_page("Sign-in failed."))
        self.app.throttle.success(client)
        token, _ = self.app.sessions.create(self.app.username, replacing=self.cookie_token())
        self.log_message("login succeeded for %s", self.app.username)
        self.redirect("/", self.session_cookie(token))

    def logout(self):
        if self.command != "POST":
            return self.respond(405, b"Method not allowed.\n", "text/plain; charset=utf-8",
                                [("Allow", "POST")])
        if not self.same_origin():
            return self.respond(403, b"Cross-origin request refused.\n", "text/plain; charset=utf-8")
        token = self.cookie_token()
        session = self.app.sessions.get(token)
        if session is not None:
            form = self.read_form()
            if form is None:
                return
            if not session.csrf_matches(form.get("csrf_token")):
                return self.respond(403, b"Invalid form token.\n", "text/plain; charset=utf-8")
            self.app.sessions.revoke(token)
        self.redirect("/login", self.cleared_cookie())

    # -- panel-local domain routes -----------------------------------------

    def send_json(self, status, body, headers=()):
        data = (json.dumps(body, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
        self.respond(status, data, "application/json", headers)

    def panel_api(self, session):
        """GET state and entry, POST save and update (domain_writes.py), GET and
        POST a domain's notification settings (domain_notifications_api.py). The save gets the
        preview's checks in the preview's order, all on headers: session,
        exact Origin and Sec-Fetch-Site, the session CSRF token, then path,
        framing, size and media type. Only then is the body read, through
        the deadline reader. The actor is the session's user."""
        if session is None:
            return self.json_error(401, "unauthenticated", "Sign in to use the panel.")
        writer = self.app.writer
        route = self.path.split("?", 1)[0]
        grouped = {}
        for name, value in self.headers.items():
            grouped.setdefault(name.lower(), []).append(value)
        state = {"expired": False}
        try:
            if route == domain_writes.STATE_PATH:
                domain_writes.check_state(self.command, self.path, grouped)
                return self.send_json(*writer.state())
            if route.startswith(domain_writes.ENTRY_PREFIX):
                domain = domain_writes.check_entry(self.command, self.path, grouped)
                return self.send_json(*writer.entry(domain))
            notifications = domain_notifications_api.route_domain(route) is not None
            if notifications and self.command != "POST":
                domain = domain_notifications_api.check_get(self.command, self.path, grouped)
                return self.send_json(*domain_notifications_api.Notifications(writer, self.app.gateway).read(domain))
            importing = domain_import_api.is_route(route)
            analysing = server_analysis_api.is_route(route)
            if not notifications and not importing and not analysing and route not in (domain_writes.SAVE_PATH, domain_writes.UPDATE_PATH):
                raise panel_gateway.Refusal(404, "not_found", "No such panel endpoint.")
            if self.command == "POST":
                if not self.same_origin():
                    return self.json_error(403, "forbidden", "The request did not come from the panel.")
                tokens = self.header_list(CSRF_HEADER)
                if len(tokens) != 1 or not session.csrf_matches(tokens[0]):
                    return self.json_error(403, "csrf_failed", "The panel form token is not valid.")
                if not writer.enabled and not analysing:
                    return self.json_error(403, "saving_disabled",
                                           "Saving is not enabled on this Master.")
            origins = frozenset({self.app.origin})
            if notifications:
                domain, length = domain_notifications_api.check_post(self.command, self.path,
                                                                     grouped, origins)
            elif importing or analysing:
                length = domain_writes.check_save(self.command, self.path, grouped, origins,
                                                  path=route, limit=(server_analysis_api.MAX_BODY_BYTES
                                                                     if analysing else domain_import_api.MAX_BODY_BYTES))
            else:
                length = domain_writes.check_save(self.command, self.path, grouped, origins,
                                                  path=route)
            read, state = self.deadline_reader()
            raw = panel_gateway.read_request_body(read, length)
            if notifications:
                verb = "notifications"
                status, body, headers = domain_notifications_api.Notifications(writer).save(
                    domain, raw, session.username)
            elif analysing:
                verb = "analysis"
                status, body, headers = server_analysis_api.preview(raw, session.username)
            elif importing:
                verb = "import"
                action = "preview" if route == domain_import_api.PREVIEW_PATH else "add"
                status, body, headers = getattr(domain_import_api.Importer(writer), action)(
                    raw, session.username)
            else:
                verb = "save" if route == domain_writes.SAVE_PATH else "update"
                status, body, headers = getattr(writer, verb)(raw, session.username)
        except panel_gateway.Refusal as refusal:
            if state["expired"]:
                return self.json_error(408, "request_timeout", "The request body did not arrive in time.")
            allow = [("Allow", refusal.allow)] if refusal.status == 405 else []
            return self.json_error(refusal.status, refusal.code, refusal.message, allow)
        result = body.get("save") or body.get("import") or {}
        self.log_message("domain %s %s for %s by %s", verb, result.get("status", status),
                         result.get("domain"), session.username)
        self.send_json(status, body, headers)

    # -- operator API ------------------------------------------------------

    def api(self, session):
        """Every check before the gateway is called; a refused body is
        never read (the connection is closed instead)."""
        if session is None:
            return self.json_error(401, "unauthenticated", "Sign in to use the panel.")
        if (panel_gateway.is_preview(self.path) or panel_gateway.onboarding_route(self.path) in ("create", "cancel")
                or panel_gateway.telegram_route(self.path) in panel_gateway.TELEGRAM_KINDS) and self.command == "POST":
            if not self.same_origin():
                return self.json_error(403, "forbidden", "The request did not come from the panel.")
            tokens = self.header_list(CSRF_HEADER)
            if len(tokens) != 1 or not session.csrf_matches(tokens[0]):
                return self.json_error(403, "csrf_failed", "The panel form token is not valid.")
            read, state = self.deadline_reader()
        else:
            read, state = None, {"expired": False}
        status, headers, data = self.app.gateway.handle(
            self.command, self.path, list(self.headers.items()), read_body=read)
        if state["expired"]:
            return self.json_error(408, "request_timeout", "The request body did not arrive in time.")
        self.send_response(status)
        given = {name.lower() for name, _ in headers}
        for name, value in SECURITY_HEADERS:
            if name.lower() not in given:
                self.send_header(name, value)
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)


class PanelServer(ThreadingHTTPServer):
    """TLS is negotiated in the connection's own thread, under a timeout,
    so a slow handshake never blocks accept(). At most `max_connections`
    are handled at once; more are closed at once."""

    daemon_threads = True
    block_on_close = False

    def __init__(self, address, app, ssl_context, max_connections=MAX_CONNECTIONS):
        if ssl_context is None and not is_loopback(address[0]):
            raise ValueError("without TLS the panel listens on loopback only")
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        self.app = app
        self.ssl_context = ssl_context
        self._slots = threading.BoundedSemaphore(max_connections)
        super().__init__(address, PanelHandler)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def finish_request(self, request, client_address):
        if self.ssl_context is None:
            return super().finish_request(request, client_address)
        request.settimeout(REQUEST_TIMEOUT)
        try:
            secure = self.ssl_context.wrap_socket(request, server_side=True)
        except OSError:
            return
        try:
            self.RequestHandlerClass(secure, client_address, self)
        finally:
            secure.close()


def build_server(config, ssl_context, gateway=None, credentials=None):
    """A PanelServer from load_config() settings. Tests may pass
    ssl_context=None on loopback; serve() always passes TLS."""
    username, password_hash = credentials or auth.load_credentials(config["credentials"])
    gateway = gateway or panel_gateway.PanelGateway(config["operator_socket"])
    app = PanelApp(config["origin"], username, password_hash, gateway,
                   sessions=auth.SessionStore(idle_timeout=config["idle_timeout"],
                                              lifetime=config["session_lifetime"]),
                   allow_http_origin=ssl_context is None,
                   writer=domain_writes.DomainWriter(config["domain_config"],
                                                     config["domain_state_dir"]))
    return PanelServer((config["listen"], config["port"]), app, ssl_context)


# ----------------------------------------------------------------------
# Command line
# ----------------------------------------------------------------------

def read_new_password():
    if sys.stdin.isatty():
        first = getpass.getpass("New panel password: ")
        if first != getpass.getpass("Repeat the password: "):
            raise ValueError("the passwords do not match")
        return first
    return sys.stdin.readline().rstrip("\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    hashing = commands.add_parser("hash-password", help="write the local credentials file")
    hashing.add_argument("--credentials", required=True)
    hashing.add_argument("--username", default="admin")
    serving = commands.add_parser("serve", help="run the panel over HTTPS")
    serving.add_argument("--config", required=True)
    args = parser.parse_args(argv)

    try:
        if args.command == "hash-password":
            auth.write_credentials(args.credentials, args.username, read_new_password())
            print(f"Wrote {args.credentials} for {args.username}.")
            return 0
        isolation.enforce()     # fail closed before any configuration is read
        config = load_config(args.config)
        isolation.enforce_config(config)   # the paths provisioning verified, before bind
        server = build_server(config, tls_context(config["tls_cert"], config["tls_key"]))
    except (OSError, ValueError, ssl.SSLError) as error:
        print(f"app.py: {error}", file=sys.stderr)
        return 2
    print(f"Panel listening on {config['listen']}:{config['port']} for {config['origin']}",
          file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
