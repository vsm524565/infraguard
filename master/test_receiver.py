#!/usr/bin/env python3

from http.server import BaseHTTPRequestHandler, HTTPServer
import json


class InfraGuardHandler(BaseHTTPRequestHandler):

    def do_POST(self):

        if self.path != "/api/v1/messages":
            self.send_response(404)
            self.end_headers()
            return

        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length)

        try:
            message = json.loads(body)
        except json.JSONDecodeError:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b"Invalid JSON")
            return

        print("\n=== InfraGuard Message Received ===")
        print(json.dumps(message, indent=2))

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()

        response = {
            "status": "accepted"
        }

        self.wfile.write(
            json.dumps(response).encode("utf-8")
        )


if __name__ == "__main__":

    server = HTTPServer(
        ("127.0.0.1", 8080),
        InfraGuardHandler
    )

    print("InfraGuard test Master listening on 127.0.0.1:8080")

    server.serve_forever()
