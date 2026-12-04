# Authenticated panel web layer: reads and the setup preview

This checkpoint puts the existing static panel (`master/panel/static/`), the read gateway and the domain setup preview POST behind a local, authenticated web process. It follows the Master panel design and stays within the [domain setup API](domain-setup-api.md) contract. It saves no domain setup, changes no cron, sends no alerts and is not packaged or installed.

| File | Purpose |
|---|---|
| `master/panel/auth.py` | scrypt password hashes, the credentials file, server-side sessions with CSRF tokens, login throttling |
| `master/panel/app.py` | HTTP handling, TLS server, configuration, the `hash-password` and `serve` commands |
| `master/panel/static/domain-setup-client.js` | Sends the session's CSRF token with the preview POST when the page provides one |
| `tests/test_panel_auth.py` | Units for `auth.py` and live loopback servers for the HTTP behaviour, with an optional TLS case |

The unauthenticated local harness (`python3 -m tests.test_panel_gateway --serve`) is unchanged. It has no CSRF tag, so the client sends no token there.

## Running it locally

```sh
python3 master/panel/app.py hash-password --credentials /path/panel-credentials.json --username admin
python3 master/panel/app.py serve --config /path/panel.json
```

`hash-password` prompts twice on a terminal or reads one line from stdin. It writes `{"username", "password_hash"}` atomically with mode 0600. The configuration is JSON:

```json
{
  "origin": "https://master.example:8443",
  "credentials": "/path/panel-credentials.json",
  "tls_cert": "/path/cert.pem",
  "tls_key": "/path/key.pem",
  "listen": "127.0.0.1",
  "port": 8443,
  "operator_socket": "/run/infraguard-operator/operator.sock",
  "idle_timeout": 1800,
  "session_lifetime": 43200
}
```

The first four keys are required. Unknown keys are refused, including any `password` or `password_hash`. The password hash lives only in the credentials file. That file is refused if it is group-writable or accessible to others. `serve` always uses TLS 1.2 or later and listens on loopback unless `listen` says otherwise. The origin must be `https://host[:port]`, written exactly as browsers send it. The web process account must be in the `infraguard-operator` group to reach the socket.

## Request flow

Every request has to carry `Host` equal to the canonical origin's host. This blocks DNS rebinding. All requests are HTTP/1.0, one per connection, so an unread body never reaches a following request.

| Path | Unauthenticated | Authenticated |
|---|---|---|
| `GET /login` | Sign-in form | Redirect to `/` |
| `POST /login` | Origin check → throttle → form (≤ 4 KiB, body deadline) → constant-work check | Same, and the presented session ends (rotation) |
| `POST /logout` | Clears the cookie | Origin check, then the form `csrf_token` must match the session; ends the session |
| `GET /panel.css` | Served (used by the sign-in page) | Served |
| `GET /`, `/index.html` | 303 to `/login` | `index.html` with the CSRF `<meta>` and a sign-out form inserted |
| `GET /<asset>` | 303 to `/login` | Only files from `static/` read at start-up. No path is resolved per request. |
| `/api/...` reads | 401 JSON, no upstream | `PanelGateway.handle()` |
| `POST` preview | 401 JSON, body not read, no upstream | Origin and Sec-Fetch-Site → `X-CSRF-Token` → `PanelGateway.handle()` with the deadline reader |

For the preview, every check before the gateway runs on headers alone. An unauthenticated, cross-origin or CSRF-failing request is answered before any of its body is read and before the gateway or socket is touched. The gateway then applies its own checks: the same Origin (configured to the canonical origin only), Content-Length, the 16 KiB limit and `application/json`. Only then does it read the body. The gateway rebuilds the upstream request. Cookies, the CSRF token and other browser headers are never forwarded.

## Design decisions

- **Sessions.** Each token is 32 random bytes in `__Host-infraguard-session`, set with `Path=/; Secure; HttpOnly; SameSite=Strict` and no `Domain`. The server keeps only the token's SHA-256. Sessions expire after 30 minutes idle or 12 hours in total. At most 32 are held: expired ones are dropped first, then the least recently used. They live in memory, so a restart signs everyone out. That is the documented restart case. Sign-in always issues a new token and ends the one presented. Sign-out ends it on the server and clears the cookie.
- **CSRF.** Each session has its own random token, compared in constant time. The page receives it in `<meta name="infraguard-csrf">` and the preview client sends it as `X-CSRF-Token`. The sign-out form carries it as a hidden field. A token from another session or from before rotation fails. The token is layered on top of the exact Origin check, the Sec-Fetch-Site check, SameSite=Strict and the fact that no CORS preflight is ever granted. Sign-in, which has no session yet, is protected by the Origin check.
- **Passwords.** scrypt with n=2^15, r=8, p=1 (32 MiB), a 16-byte salt and a 32-byte key. Stored parameters are bounds-checked. Every attempt does the full hash, and the username comparison is also constant time. Passwords are 12 to 1024 characters.
- **Throttling.** Failed sign-ins are limited to 5 per client address and 30 in total per 5 minutes, checked before the hash work. The answer is 429 with `Retry-After`. Memory is bounded at 1024 client records, with the stalest dropped first; the overall limit still applies. A success clears that client's record. Behind a local reverse proxy every client has the same address, so the per-client limit then acts as the overall one.
- **Body deadline.** A request body (preview or form) must arrive within 10 s in total. The reader sets the socket timeout to the time left and uses `read1`, which makes at most one receive per call. A trickled body therefore cannot outlast the deadline. On expiry the answer is 408 `request_timeout` and nothing is forwarded.
- **Connections.** TLS is negotiated in the connection's own thread with a 10 s timeout, so a silent client never blocks `accept()`. Each receive times out after 10 s. At most 32 connections are handled at once, and more are closed immediately. After a body-bearing request the server stops sending and discards the rest of the incoming data for up to 2 s or 64 KiB before closing (a lingering close). The discarded data is never processed. Without this, closing with unread data would reset the connection and the browser could lose the 401 or 403.
- **Headers.** All responses carry `Cache-Control: no-store`, `nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin` and a CSP of `default-src 'none'; script-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'`. Python and server versions are hidden. The referrer policy is `same-origin`, not `no-referrer`: under `no-referrer` browsers send `Origin: null` on native form POSTs, which the exact Origin check refuses, so sign-in and sign-out would fail in a real browser. `same-origin` keeps the real Origin on the panel's own forms and still sends no referrer to any other site. `Origin: null` stays refused.
- **Testable entry point.** `PanelApp` holds the policy objects and the gateway. `PanelServer(address, app, ssl_context)` serves it, and `build_server(config, ssl_context)` wires both from the configuration. Plain HTTP is accepted only on a loopback address and only when built directly. Tests do this, while `serve` always passes TLS.

## Deferred

| Item | Reason |
|---|---|
| CSP allows `'unsafe-inline'` styles | `domains.js` sets inline `style` attributes. Move them to classes, then drop it. |
| No HSTS header | Add it with the real deployment hostname, so that it does not pin `localhost`. |
| Headers are bounded per receive (10 s), not overall | The connection cap limits the effect. An overall header deadline needs a custom request-line reader. |
| No audit log of sign-ins | Outcomes go to stderr only. `audit.py` belongs to Stage A Audit. |
| Single administrator, no password change in the panel | As the design requires: provisioning is local. |
| Packaging and systemd unit, operator group membership | Out of scope for this checkpoint. |
