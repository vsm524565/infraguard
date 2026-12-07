"""Receiver listeners and their TLS settings (docs/architecture/agent-tls.md).

master.conf keys:
  MASTER_TLS_CERT_FILE, MASTER_TLS_KEY_FILE  owner-provisioned PEM pair,
                                             both or neither
  MASTER_TLS_PORT                            HTTPS port (default 8444; the
                                             panel's 8443 is separate)
  MASTER_PLAIN_HTTP                          yes: also serve plain HTTP on
                                             MASTER_PORT (lab or staged
                                             migration); default no

Startup refuses a partial, unreadable, unsafe, mismatched, expired or
not-yet-valid TLS configuration, and refuses to run with neither TLS nor
an explicit MASTER_PLAIN_HTTP=yes. Nothing secret is ever printed.
"""

import os
import socket
import ssl
import stat
import time
from http.server import HTTPServer

DEFAULT_TLS_PORT = 8444
HANDSHAKE_TIMEOUT = 10
TLS_KEYS = ("MASTER_TLS_CERT_FILE", "MASTER_TLS_KEY_FILE", "MASTER_TLS_PORT",
            "MASTER_PLAIN_HTTP")


class TLSConfigError(ValueError):
    """A configuration the receiver refuses to start with."""


def settings(config, environ=None):
    """The four TLS keys from master.conf, each overridable by
    INFRAGUARD_<KEY> in the environment (tests)."""
    environ = os.environ if environ is None else environ
    return {key: environ.get(f"INFRAGUARD_{key}", config.get(key, "")).strip()
            for key in TLS_KEYS}


def _check_file(path, what, private):
    if not os.path.isabs(path):
        raise TLSConfigError(f"{what} must be an absolute path.")
    try:
        info = os.lstat(path)
    except OSError as error:
        raise TLSConfigError(f"{what} {path} cannot be read ({error.strerror}).") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise TLSConfigError(f"{what} {path} is not a regular file.")
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o022:
        raise TLSConfigError(f"{what} {path} is writable by group or others.")
    if private and mode & 0o004:
        raise TLSConfigError(f"{what} {path} is readable by everyone.")
    try:
        with open(path, "rb"):
            pass
    except OSError as error:
        raise TLSConfigError(f"{what} {path} cannot be read ({error.strerror}).") from None


def _port(value, what):
    if not value.isascii() or not value.isdigit() or not 1 <= int(value) <= 65535:
        raise TLSConfigError(f"{what} must be a port number.")
    return int(value)


def certificate_summary(cert_file, now=None):
    """Subject, SAN and validity of the certificate; refuses an expired or
    not-yet-valid one."""
    try:
        decoded = ssl._ssl._test_decode_cert(cert_file)  # pylint: disable=protected-access
    except (AttributeError, ssl.SSLError, OSError):
        raise TLSConfigError(f"Certificate {cert_file} is not a readable PEM certificate.") from None
    now = time.time() if now is None else now
    not_before = ssl.cert_time_to_seconds(decoded["notBefore"])
    not_after = ssl.cert_time_to_seconds(decoded["notAfter"])
    if now < not_before:
        raise TLSConfigError(f"Certificate {cert_file} is not valid before {decoded['notBefore']}.")
    if now > not_after:
        raise TLSConfigError(f"Certificate {cert_file} expired on {decoded['notAfter']}.")
    names = [value for kind, value in decoded.get("subjectAltName", ()) if kind in ("DNS", "IP Address")]
    if not names:
        raise TLSConfigError(f"Certificate {cert_file} has no subjectAltName DNS or IP entry; "
                             "Agents verify the host name against it.")
    return {"names": names, "not_after": decoded["notAfter"]}


def server_context(cert_file, key_file):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        context.load_cert_chain(cert_file, key_file)
    except ssl.SSLError:
        raise TLSConfigError("The TLS certificate and key do not match or are not valid PEM.") from None
    except OSError as error:
        raise TLSConfigError(f"The TLS certificate or key cannot be read ({error.strerror}).") from None
    return context


def plan_listeners(values, http_port):
    """[(scheme, port, ssl_context or None, summary)] in start order.
    Raises TLSConfigError for anything the receiver must not start with."""
    cert, key = values["MASTER_TLS_CERT_FILE"], values["MASTER_TLS_KEY_FILE"]
    plain = values["MASTER_PLAIN_HTTP"] or "no"
    if plain not in ("yes", "no"):
        raise TLSConfigError("MASTER_PLAIN_HTTP must be yes or no.")
    if bool(cert) != bool(key):
        raise TLSConfigError("MASTER_TLS_CERT_FILE and MASTER_TLS_KEY_FILE must be set together.")
    if not cert and values["MASTER_TLS_PORT"]:
        raise TLSConfigError("MASTER_TLS_PORT is set but no TLS certificate and key are configured.")
    if not cert and plain != "yes":
        raise TLSConfigError("No TLS certificate is configured. Set MASTER_TLS_CERT_FILE and "
                             "MASTER_TLS_KEY_FILE, or MASTER_PLAIN_HTTP=yes for a lab or a migration.")
    listeners = []
    if cert:
        tls_port = _port(values["MASTER_TLS_PORT"] or str(DEFAULT_TLS_PORT), "MASTER_TLS_PORT")
        if plain == "yes" and tls_port == http_port:
            raise TLSConfigError("MASTER_TLS_PORT must differ from MASTER_PORT while plain HTTP is on.")
        _check_file(cert, "Certificate", private=False)
        _check_file(key, "Private key", private=True)
        summary = certificate_summary(cert)
        listeners.append(("https", tls_port, server_context(cert, key), summary))
    if plain == "yes":
        listeners.append(("http", http_port, None, None))
    return listeners


class TLSHTTPServer(HTTPServer):
    """HTTPServer whose connections are TLS. The handshake runs in
    get_request under HANDSHAKE_TIMEOUT, so a client that never completes
    it costs at most that long; a failed handshake only drops that
    connection (socketserver ignores the OSError)."""

    def __init__(self, address, handler, context):
        self.ssl_context = context
        super().__init__(address, handler)

    def get_request(self):
        connection, address = self.socket.accept()
        try:
            connection.settimeout(HANDSHAKE_TIMEOUT)
            return self.ssl_context.wrap_socket(connection, server_side=True), address
        except (OSError, socket.timeout):
            connection.close()
            raise
