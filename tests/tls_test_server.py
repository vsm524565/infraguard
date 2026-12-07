"""Loopback test server for tests/test_tls_transport.sh.

    python3 -I tls_test_server.py PORT_FILE LOG_FILE MODE [CERT KEY]

MODE: ok (200), redirect (301 to LOCATION in env TLS_TEST_REDIRECT).
With CERT and KEY it speaks TLS 1.2+, otherwise plain HTTP. Binds
127.0.0.1 on a free port, writes the port to PORT_FILE and appends one
line per request to LOG_FILE: METHOD PATH sha256(body).
"""

import hashlib
import os
import ssl
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT_FILE, LOG_FILE, MODE = sys.argv[1:4]
CERT_KEY = sys.argv[4:6]


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        with open(LOG_FILE, "a", encoding="utf-8") as log:
            log.write(f"POST {self.path} {hashlib.sha256(body).hexdigest()}\n")
        if MODE == "redirect":
            self.send_response(301)
            self.send_header("Location", os.environ["TLS_TEST_REDIRECT"])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = b'{"status":"accepted"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


server = HTTPServer(("127.0.0.1", 0), Handler)
server.handle_error = lambda request, address: None  # client aborts are expected here
if CERT_KEY:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(*CERT_KEY)
    server.socket = context.wrap_socket(server.socket, server_side=True)
with open(PORT_FILE + ".tmp", "w", encoding="utf-8") as handle:
    handle.write(str(server.server_address[1]))
os.replace(PORT_FILE + ".tmp", PORT_FILE)
server.serve_forever()
