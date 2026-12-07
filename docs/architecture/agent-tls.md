# Agent-to-Master TLS

Roadmap step 3, transport part only. Enrollment sessions, Agent removal and
signed releases are separate work. The panel's HTTPS on 8443 is independent
and unchanged.

## Policy

Every Agent message goes through one function, `send_message_http` in
`transport/http.sh`: heartbeats, diagnostics, delayed results resent from
`pending/`, and enrollment requests (`send_agent_enrollment_request` in
`agent/enrollment.sh`). No other Agent code runs curl against the Master
(checked by `tests/test_tls_transport.sh`).

| Endpoint | What the transport does |
|---|---|
| `https://…` | `curl -q --proto =https --tlsv1.2 --cacert <trust file> --capath <nonexistent> --pinnedpubkey <pins> --noproxy '*'` |
| `http://…` | only if the policy says `ALLOW_PLAIN_HTTP=yes`: `curl -q --proto =http --noproxy '*'` |
| anything else | refused before any connection |

**Endpoints the transport accepts.** Only `http(s)://` followed by a host name, an IPv4 address or a
bracketed IPv6 address, an optional port and a plain path. User information, a query, a fragment, spaces
or control characters are all refused.

**The `https://` checks.** A connection is accepted only when **all** of these hold:

1. **Chain.** The Master's certificate chains to a certificate in the provisioned trust file. That is the
   only trust anchor: the system store and the system certificate directory are never used.
2. **Host name.** The endpoint's host matches a subjectAltName (DNS name or IP address) of that leaf
   certificate. This is curl's normal verification.
3. **Pin.** The SHA-256 of the leaf certificate's **SubjectPublicKeyInfo** (the DER-encoded public key and
   its algorithm, the "SPKI") equals one of the configured pins (`--pinnedpubkey sha256//…`). Pins are
   **mandatory** for HTTPS.

**curl and redirects.**
- `-q` is curl's first argument, so `~/.curlrc` is never read.
- `--noproxy '*'` ignores every proxy variable: the connection always goes directly to the configured host.
- No redirect is followed, and any reply other than 2xx is not a delivery, including a 3xx. An enrollment
  answered by a redirect is therefore not a success.
- The body goes to curl on standard input, never on its command line.

**SPKI pin versus leaf-certificate identity.**
- **What the pin binds.** It binds the Master's **key pair**, not one certificate.
  - A certificate reissued for the same key (renewed validity, other names, another issuer) still matches
    the pin. It must still pass the chain and host-name checks above.
  - A certificate with a new key never matches until its pin is configured.
- **What the pin does not do.** It does not replace checks 1 and 2. An expired certificate, a certificate
  for another host name, or one from an issuer that is not trusted is refused even when its key matches a
  pin.
- **What the certificate decides.** The leaf certificate decides *which names* and *which time window* are
  valid. The pin decides *which key* may stand behind them.
- **Only the leaf.** curl checks the pin against the leaf key only. Pins of an intermediate or CA key are
  not supported.

**What a refusal does.** A policy refusal (exit 111) sends nothing. Neither does a TLS failure (curl 35, 51,
58, 60, 77, 90 and similar). Either way the message is treated as undelivered and kept for a later attempt,
like an unreachable Master. Queued results are never discarded because of a trust problem, and there is
never a fallback to plain HTTP. The policy is read on every send, so a changed or removed trust file takes
effect at once.

**What the trust file can contain.** The trust file holds one to four PEM certificates. It can be the
Master's own certificate (exact-certificate trust; a self-signed certificate works this way) or the private
CA that issued it. The certificate must name the host the Agents use, as a DNS name or IP address in its
subjectAltName.

## Files and owners

| Host | File | Owner / mode | Written by |
|---|---|---|---|
| Agent | `/etc/infraguard-tls/` | root:infraguard 0750 | installer |
| Agent | `/etc/infraguard-tls/master-ca.pem` | root:infraguard 0640 | installer, from `INFRAGUARD_MASTER_CA_FILE` |
| Agent | `/etc/infraguard-tls/master-tls.conf` | root:infraguard 0640 | installer: `ALLOW_PLAIN_HTTP=yes|no`, `PIN_SHA256=<b64>[,<b64>]` (required for HTTPS) |
| Master | `/etc/infraguard-master/tls/` | root:infraguard-master 0750 | installer |
| Master | `…/tls/receiver.crt` | root:infraguard-master 0644 | installer, from `INFRAGUARD_MASTER_TLS_CERT` |
| Master | `…/tls/receiver.key` | root:infraguard-master 0640 | installer, from `INFRAGUARD_MASTER_TLS_KEY` |
| Master | `master.conf` keys | existing owner and mode | installer: `MASTER_TLS_CERT_FILE`, `MASTER_TLS_KEY_FILE`, `MASTER_TLS_PORT` (default 8444), `MASTER_PLAIN_HTTP=yes|no` |

**Why not `/etc/infraguard/tls`.** The Agent trust directory is deliberately **not** under `/etc/infraguard`,
which is owned by the Agent account: that account could rename and replace a directory inside it.

**Root-controlled trust (Agent).** On every send the transport requires:
- the policy file and the trust file to be regular files, not links, owned by root, and not writable by the
  group or by others;
- **every directory above them**, up to `/` (`/etc/infraguard-tls`, `/etc`, `/`), to be a non-link
  directory owned by root that the group and others cannot write.

A file the Agent account owns is refused, even at mode 0600.

**No overrides.**
- The paths, the trusted owner (uid 0) and the trust root (`/`) are assigned unconditionally when
  `transport/http.sh` is sourced. No environment variable, and so nothing in the Agent-writable `agent.conf`
  (an `EnvironmentFile`), can move or relax them.
- Tests reassign these shell variables in their own process after sourcing.
- The policy file accepts exactly the two keys above; any other line is refused. There is no configurable CA
  path: the certificate always sits next to the policy file.

**Master side.** The receiver refuses a key readable by everyone, and a certificate or key writable by the
group or by others.

**Trust is never taken from the network.**
- The installers accept only local regular files the owner provisioned. URLs and links are refused, and so
  is a certificate file that contains a private key.
- Nothing is derived from the bootstrap download or from a first connection (no trust on first use).

**Upgrades.** Every value is kept by upgrades that do not set it again. The files are part of each
installer's upgrade backup, so a failed upgrade restores them, and on the Master `master.conf` too. Logs
show only subjects, expiry dates, fingerprints and the mode, never key material.

## Receiver

`master/tls_config.py`, used by `master/receiver.py`:

- **Certificate and key.** `MASTER_TLS_CERT_FILE` and `MASTER_TLS_KEY_FILE` must be set both or neither.
- **Neither set.** The receiver starts only with `MASTER_PLAIN_HTTP=yes`.
- **Refusals.** Startup is refused with exit status 2 and one `ERROR:` line, with no restart loop
  (`RestartPreventExitStatus=2`), when the certificate or key:
  - is missing, unreadable, a link, or has an unsafe mode;
  - is invalid PEM, or the key does not match the certificate;
  - is expired or not yet valid, or the certificate has no subjectAltName.
- **TLS.** TLS 1.2 or later is served on `MASTER_TLS_PORT`. The handshake is bounded to 10 s per
  connection, and a failed handshake drops only that connection.
- **Plain HTTP.** With `MASTER_PLAIN_HTTP=yes`, plain HTTP is also served on `MASTER_PORT`, which must
  differ from the TLS port.
- **One thread.** Both listeners are served by one thread, one request at a time, as before.

Startup prints each listener, the certificate names and the certificate's expiry.

## Installation

Agent (HTTPS):

```bash
sudo AGENT_PACKAGE_URL=… AGENT_PACKAGE_SHA256=… \
     INFRAGUARD_MASTER_ENDPOINT=https://master.example.lan:8444 \
     INFRAGUARD_MASTER_CA_FILE=/root/master-ca.pem \
     INFRAGUARD_MASTER_PIN_SHA256=<base64 SHA-256 of the Master certificate's SPKI> \
     ./install-agent.sh
```

Master:

```bash
sudo MASTER_PACKAGE_URL=… MASTER_PACKAGE_SHA256=… \
     INFRAGUARD_MASTER_TLS_CERT=/root/receiver.crt INFRAGUARD_MASTER_TLS_KEY=/root/receiver.key \
     [INFRAGUARD_MASTER_TLS_PORT=8444] [INFRAGUARD_MASTER_PLAIN_HTTP=yes] \
     ./install-master.sh
```

- **Fresh installs.** These need TLS, or an explicit `INFRAGUARD_ALLOW_PLAIN_HTTP=yes` on the Agent and
  `INFRAGUARD_MASTER_PLAIN_HTTP=yes` on the Master.
- **Upgrades of installations from before TLS.** These keep working over plain HTTP. The installer writes
  the explicit permission (`ALLOW_PLAIN_HTTP=yes`, `MASTER_PLAIN_HTTP=yes`) and logs a warning. Nothing
  converts an `http://` endpoint to `https://` by itself.
- **Pins.** HTTPS needs `INFRAGUARD_MASTER_PIN_SHA256` (one pin, or two during a rotation).
  `INFRAGUARD_MASTER_PIN_SHA256=none` is refused for an `https://` endpoint.
- **Withdrawing the permission.** Moving an Agent to an `https://` endpoint withdraws its plain HTTP
  permission, unless `INFRAGUARD_ALLOW_PLAIN_HTTP=yes` is given again.
- **Firewall.** The Master firewall step opens `MASTER_TLS_PORT` when TLS is configured, and `MASTER_PORT`
  while plain HTTP is on.

Pin of a certificate's public key (SPKI), computed by the owner from the certificate file:

```bash
openssl x509 -in receiver.crt -noout -pubkey | openssl pkey -pubin -outform der |
    openssl dgst -sha256 -binary | base64
```

## Staged migration (HTTP → HTTPS)

1. **Certificate.** Issue the Master certificate, with the subjectAltName the Agents will use, from a CA or
   as a self-signed certificate the owner controls. Copy only the certificate to each Agent, by a channel
   that is not the Agent-to-Master connection.
2. **Master: TLS alongside HTTP.** Upgrade or rerun the Master installer with the TLS options and
   `INFRAGUARD_MASTER_PLAIN_HTTP=yes`. The receiver then serves HTTPS on 8444 and HTTP on 8080.
3. **Agents in batches.** Rerun the Agent installer with `INFRAGUARD_MASTER_ENDPOINT=https://…:8444`,
   `INFRAGUARD_MASTER_CA_FILE` and `INFRAGUARD_MASTER_PIN_SHA256`. Check each batch in the fleet view, and check `Master transport: HTTPS` in
   the Agent journal.
4. **Close HTTP.** When no Agent uses HTTP, rerun the Master installer with
   `INFRAGUARD_MASTER_PLAIN_HTTP=no`. The receiver stops listening on 8080. The installer does not close a
   firewall rule it opened earlier: remove 8080/tcp by hand, and from `/etc/infraguard-master/firewall-ports`.
   Agents still on `http://` keep their results queued (bounded by the pending limits) until moved.

## Certificate rotation with a bounded overlap

**The overlap is bounded.** There are at most two pins and at most four certificates in the trust file, and
the overlap lasts only from step 1 to step 4. An unexpected certificate (not in the trust file, or with a
key matching no pin) always fails closed.

1. **Trust both.** Put the current and the next certificate, or their CA, in each Agent's trust file, and
   both pins (`INFRAGUARD_MASTER_PIN_SHA256=<current>,<next>`). A renewal that keeps the same key needs no
   pin change. Do this by rerunning the
   installer with the combined PEM file.
2. **Switch the Master.** Rerun the Master installer with the new certificate and key, and restart the
   receiver.
3. **Check.** Confirm every Agent delivers. An Agent missing the new trust keeps its results queued and logs
   a TLS verification failure.
4. **Drop the old one.** Remove the old certificate and pin from the Agents: a trust file with only the new
   certificate, and `INFRAGUARD_MASTER_PIN_SHA256=<next>`.

## Limitations

- **No client certificates.** Agents still authenticate with their Ed25519 signatures.
- **Enrollment is not changed.** It uses the shared transport, so it gets the same TLS policy, but no
  enrollment flow is added here.
- **One thread.** A client that stalls its handshake holds the receiver for up to 10 s, as a slow HTTP
  request already could.
- **No revocation checking.** Rotation, removing the old certificate from every trust file, is the way to
  retire a certificate.
- **No release signing.** The installers and packages are still fetched as before (step 3, release part).
- **No live verification yet.** An authorized lab capture is still to be done (unreadable payloads, refusal
  of an unexpected certificate).
