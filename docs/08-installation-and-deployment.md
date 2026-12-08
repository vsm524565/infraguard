# Installation and Deployment

InfraGuard uses an autonomous build, publish, bootstrap, and installation workflow.

## Canonical Deployment Flow

```text
Source
  ↓
Build
  ↓
Validate package
  ↓
Publish to HTTP distribution directory
  ↓
Bootstrap
  ↓
Download package
  ↓
Validate package
  ↓
Stage
  ↓
Backup existing installation
  ↓
Activate
  ↓
Initialize / configure
```

No manual package extraction or production file copying is required.

## Distribution Servers

### Agent

The Agent package server listens on port `8000`.

Document root:

```text
packaging/dist/
```

Published artifacts:

```text
infraguard-agent-0.3.0.tar.gz
install-agent.sh
```

### Master

The Master package server listens on port `8001`.

Document root:

```text
packaging/dist-master/
```

Published artifacts:

```text
infraguard-master-0.3.0.tar.gz
install-master.sh
```

The existing HTTP package servers are not restarted by the build process.

## Building and Publishing

### Agent

Run on the development laptop:

```bash
./packaging/build-agent.sh
```

This creates, validates, and publishes the Agent package and bootstrap.

### Master

Run on the development laptop:

```bash
./packaging/build-master.sh
```

This creates, validates, and publishes the Master package and bootstrap.

No separate copy step is required.

## Agent Deployment

Run on the target Agent server:

```bash
cd /tmp

curl -fsSL   http://<package-server>:8000/install-agent.sh   -o install-agent.sh

chmod +x install-agent.sh

sudo AGENT_PACKAGE_URL="http://<package-server>:8000" \
     AGENT_PACKAGE_SHA256="<sha256 printed by build-agent.sh>" \
     ./install-agent.sh
```

The bootstrap verifies the package checksum, then invokes the packaged installer. Builds are reproducible, so the checksum of a version never changes.

### Add a server in the internal pilot

Use the panel's **Add Server** command on the target host. Before running it, provision
the Master's CA certificate at `/etc/infraguard-bootstrap/master-ca.pem` using a trusted
channel. The command verifies the bootstrap and archive hashes and configures the
Master's HTTPS public key pin. Run the command from a terminal on the target host,
then enter the separately displayed token at the hidden prompt.

Choose the operating system family in Add Server. The installer selects the target's
package manager. See [Agent support verification](12-progress-tracker.md#agent-os-support-verification)
for the versions tested in the lab.

After any enrollment request is sent, a failed or missing response can leave the
Agent registered. The installer keeps the same Agent ID and keys and leaves the
service stopped until enrollment is confirmed. Compare the Agent ID and public key
fingerprint printed by the installer with the panel claim. The fingerprint hashes the PEM
text without its trailing newline, the same bytes sent to the Master. The panel and
installer show the first 16 hexadecimal characters of that SHA-256 digest.

- For a matching enrolled session, retry with
  `sudo /usr/local/lib/infraguard-agent/agent/enroll.sh --resume` and the original token.
  It can replay a committed enrollment for one hour.
- If that replay window has closed, compare both fields on the Master and run
  `sudo /usr/local/lib/infraguard-agent/agent/enroll.sh --resume --confirm-enrolled`.
- If the Master confirms the ID is unregistered, `--resume` can use a new enrollment token
  with the same local identity.
- To discard a pending install, first verify the ID is absent with
  `sudo infraguard-operator agent <Agent ID>` on the Master and that its session cannot
  still complete registration. Then run
  `sudo /usr/local/lib/infraguard-agent/agent/enroll.sh --abandon --agent-id <Agent ID>`
  and type the confirmation. This removes the Agent service, software, configuration
  and keys. It retains logs, recovery data and time synchronization.

### Serve onboarding packages over HTTPS

Use a separate HTTPS hostname for Agent downloads. A static web server can serve
the packages from the same machine as the Master and panel, or from a different
machine. The download host only needs the public release files.

1. Publish the verified `install-agent.sh` and `infraguard-agent-<version>.tar.gz`
   together under a versioned path such as `/infraguard/agent/0.3.14/`. Serve both
   files directly at their final URLs. The generated command does not follow
   redirects when fetching the bootstrap script.
2. From the network where new Agents run, verify the hostname and certificate,
   fetch both files over HTTPS, and compare their SHA-256 checksums with the
   release artifacts. Keep each versioned directory bound to the same files.
3. In `/etc/infraguard-master/onboarding.conf`, set `AGENT_PACKAGE_URL` to the
   versioned directory URL and set the matching `AGENT_VERSION`,
   `AGENT_BOOTSTRAP_SHA256`, and `AGENT_ARCHIVE_SHA256` together. This changes the
   generated install command. The receiver stays at `AGENT_ENDPOINT`, and existing
   Agents continue sending to their stored endpoint.
4. Create a fresh session and confirm that its command uses the new URL and that
   an Agent can download, enroll, and send its first heartbeat. Keep the previous
   onboarding configuration available to restore if the new download host fails.

### Agent installer options

Pass these as environment variables on the same `sudo` line. Options marked *saved* are written to `/etc/infraguard/agent.conf` and kept by later upgrades that do not set them again.

| Variable | Default | Purpose |
|---|---|---|
| `AGENT_PACKAGE_URL` | (required) | Where the package is served. |
| `AGENT_PACKAGE_SHA256` | (required) | Expected package checksum; a mismatch stops the install. |
| `INFRAGUARD_MASTER_ENDPOINT` | (required on first install) | Master address, e.g. `https://master.example.lan:8444` (TLS) or `http://192.168.56.105:8080` (needs `INFRAGUARD_ALLOW_PLAIN_HTTP=yes`). Never converted from one scheme to the other. *Saved.* |
| `INFRAGUARD_RUNTIME_INTERVAL` | 60 | Heartbeat interval in seconds. *Saved.* |
| `INFRAGUARD_DIAGNOSTIC_INTERVAL` | 300 | Diagnostic interval in seconds. *Saved.* |
| `INFRAGUARD_SERVICES` | `sshd\|ssh cron\|crond chronyd\|chrony` (`sshd\|ssh cron\|crond` with `INFRAGUARD_TIME_SYNC=existing`) | Monitored services; `\|` separates names of the same service on different distributions. List only services that must run on this server: from Agent 0.3.13 a stopped one makes the services status CRITICAL. *Saved.* |
| `INFRAGUARD_TIME_SYNC` | `chrony` | `chrony`: install and configure chrony. On Debian/Ubuntu this **removes systemd-timesyncd**, since the two cannot run together. `existing`: change nothing; the clock must already be synchronised by the host's own time service, or the install stops. *Saved.* |
| `INFRAGUARD_TIME_SERVERS` | (none) | Internal time servers added to chrony, e.g. `"ntp1.corp 10.0.0.5"`, for networks without public NTP. Chrony mode only. |
| `INFRAGUARD_MASTER_CA_FILE` | (required for `https://`) | Local PEM file with the Master's certificate or its private CA, provisioned by the owner; copied to the root-owned `/etc/infraguard-tls/master-ca.pem`. *Saved.* See [Agent-to-Master TLS](architecture/agent-tls.md). |
| `INFRAGUARD_MASTER_PIN_SHA256` | (required for `https://`) | One or two base64 SHA-256 pins of the Master certificate's public key (SPKI), comma-separated (two only during a key rotation); `none` removes them, `http://` endpoints only. *Saved.* |
| `INFRAGUARD_ALLOW_PLAIN_HTTP` | `no` | `yes` allows an `http://` endpoint (lab or migration only). Upgrades of Agents from before TLS keep their `http://` endpoint and get `yes` written, with a warning. *Saved.* |

**Services status (Agent 0.3.13 and later).** CRITICAL when any unit on the server has failed, or a monitored service is stopped or failed. WARNING when a monitored service is not installed (the list does not match the server), starting, stopping, or cannot be read. OK otherwise. Before 0.3.13 only failed units counted; a cleanly stopped service changed only its `service_<name>` metric. With `INFRAGUARD_TIME_SYNC=existing` the default list leaves out the time service, whose name InfraGuard does not know there; the clock diagnostic reports whether the clock is synchronised.

**Before upgrading to 0.3.13**, check that every service in each server's list is installed: a server whose list names a missing service goes to WARNING as soon as it upgrades. On the Master:

```bash
sudo python3 -c 'import glob,json; [print(p.split("/")[4][:8], (d:=json.load(open(p))["result"])["status"], {k:v for k,v in d["metrics"].items() if k.startswith("service_")}) for p in sorted(glob.glob("/var/lib/infraguard-master/diagnostics/*/latest/services.json"))]'
```

Fix any `NOT_INSTALLED` first: reinstall with a corrected `INFRAGUARD_SERVICES`, or, to return to the default list, remove the `SERVICES=` line from `/etc/infraguard/agent.conf` and restart `infraguard-agent` (the installer cannot remove the line yet, finding 25).

With `INFRAGUARD_TIME_SYNC=existing`, the clock diagnostic reads chrony if it is running, otherwise `timedatectl` (synchronised or not, without offset or server). Switching an existing Agent to `existing` removes InfraGuard's time-sync unit but leaves installed packages such as chrony in place.

**Agent 0.3.11 needs Master 0.3.10 or later.** From 0.3.11 the Agent sends diagnostic results with protocol 2 (a signed sequence number), so it can keep results that change a component's status while the Master is unreachable and send them afterwards. An older Master refuses protocol 2 with HTTP 400, and the Agent logs `Rejected by Master (HTTP 400)` every cycle. Upgrade the Master first. Heartbeats are unchanged, so the Agent still shows as online.

Kept results are stored in `/var/lib/infraguard/pending/` (at most 100, each at most 23 h 50 min old), next to `diagnostic.sequence` and `last-status`. Deleting them loses only the kept results; the Agent recreates the files.

## Master Deployment

Run on the target Master server:

```bash
cd /tmp

curl -fsSL   http://<package-server>:8001/install-master.sh   -o install-master.sh

chmod +x install-master.sh

sudo MASTER_PACKAGE_URL="http://<package-server>:8001" \
     MASTER_PACKAGE_SHA256="<sha256 printed by build-master.sh>" \
     ./install-master.sh
```

The bootstrap verifies the package checksum, then invokes the packaged installer.

**AlmaLinux / RHEL Masters (0.4.2 and later).** The installer installs `openssl` and `tar` when a minimal image lacks them, and opens the Master's port (`MASTER_PORT`, 8080) for Agents when firewalld, or an active ufw, is running. It adds the rule to the running firewall and to the saved configuration without a reload, and lists what it opened in `/etc/infraguard-master/firewall-ports`. With `INFRAGUARD_FIREWALL=no` it leaves the firewall alone and reminds you to allow the port yourself; with another firewall (plain nftables or iptables) allow TCP 8080 from the Agents by hand. Admin commands are in `/usr/sbin` (`sudo infraguard-alerts ...` works on AlmaLinux, whose sudo does not search `/usr/local/sbin`).

**Master 0.4.3 and later** also need `jq`, which the installer installs when it is missing (the domain monitoring backend uses it). They accept signed results from domain probes on `POST /api/v1/domain-results`; set a probe up with `domain-monitor/install-probe.sh` and register it with `domain-probes.sh` (see [Domain monitoring on the Master](architecture/domain-master.md)). A Master without registered probes refuses every submission.

**Master 0.4.4 and later** write a new Agent's registry record atomically (complete and 0600 from the moment it appears), so tools that read the registry never see a partial record. If removing the temporary file fails, the journal shows `WARNING: Agent <id> was enrolled, but its temporary file .enroll-… could not be removed`; the Agent is enrolled, and the leftover `.enroll-*` file in `/var/lib/infraguard-master/registry/` can be deleted.

**Master 0.4.5 and later** also run the read-only operator API (`infraguard-operator.service`) and install the `infraguard-operator` command in `/usr/bin`. The installer creates an empty `infraguard-operator` group; give an account access with `sudo usermod -aG infraguard-operator <user>` (it takes effect at the next login). Members can list servers and incidents (`infraguard-operator agents`, `agent ID`, `incidents`, `incident ID`, `--json` for scripts) but cannot read the bot token or the state files. The API listens only on the Unix socket `/run/infraguard-operator/operator.sock`, never on the network, so the firewall is unchanged. At the end of every install and upgrade the installer checks that the socket exists with the right group and mode and answers a request; otherwise it rolls back. Contract: [Operator API](architecture/operator-api.md).

**Agent-to-Master TLS.** The receiver serves HTTPS on `MASTER_TLS_PORT` (8444 by default; the panel's 8443 is separate) with an owner-provisioned certificate and key: `INFRAGUARD_MASTER_TLS_CERT` and `INFRAGUARD_MASTER_TLS_KEY` (local files, copied to `/etc/infraguard-master/tls/`), `INFRAGUARD_MASTER_TLS_PORT`. Plain HTTP on `MASTER_PORT` needs `INFRAGUARD_MASTER_PLAIN_HTTP=yes` (lab or migration); a fresh install needs TLS or that option. Upgrades of Masters from before TLS keep plain HTTP (`MASTER_PLAIN_HTTP=yes` written, with a warning). The receiver refuses to start (exit 2) on a partial, unreadable, mismatched or expired configuration. Staged migration and certificate rotation: [Agent-to-Master TLS](architecture/agent-tls.md).

The Master installer takes the same time options as the Agent: `INFRAGUARD_TIME_SYNC` (`chrony` by default, or `existing` to keep the host's own synchronised time service; saved in `master.conf` as `TIME_SYNC_MODE`) and `INFRAGUARD_TIME_SERVERS` (chrony mode only). The Master's clock matters more than an Agent's: it rejects every Agent message more than 5 minutes away from its own time.

### Alerts (Master 0.4.0 and later)

The Master sends alerts to Telegram: a component that goes CRITICAL (at once) or stays WARNING for 10 minutes, a stopped monitored service, an Agent with no heartbeat for 5 minutes (alert after about 6), the receiver not answering, and each problem's return to OK. Design: `docs/architecture/alerting.md`.

Before installing, in Telegram: create a bot with **@BotFather** (it gives a token; keep it private) and add the bot to the group that should receive the alerts. The Master needs outbound HTTPS to `api.telegram.org`.

At the end of a first install on a terminal, the installer asks `Set up Telegram alerts now? [y/N]`. Setup reads the token without showing it, checks it with Telegram, lists the chats the bot can see after you send `/start@<bot>` in the group, sends a test message, and saves the settings only after you confirm it arrived. Upgrades and unattended installs never ask (`INFRAGUARD_ALERT_SETUP=no` skips the question), and a setup that does not finish never fails the installation: the Master then runs without notifications.

| Command | Use |
|---|---|
| `sudo infraguard-alerts setup` | Set up or change the Telegram bot and group |
| `sudo infraguard-alerts test` | Send one test message with the saved settings |
| `sudo infraguard-alerts status` | List open problems and whether they were sent |
| `journalctl -u infraguard-alerts` | What was sent, delivery failures, configuration errors |

Settings are in `/etc/infraguard-master/alerting.conf` (root:infraguard-master, 0640; the bot token is never logged). Hold times, reminders and the optional outside heartbeat monitor (`ALERT_HEARTBEAT_URL`, an https URL pinged every 30 s, for example a Healthchecks check) are set there. The alerting state is in `/var/lib/infraguard-master/alerts/`.

On the first run after installing, alerting opens incidents for whatever is wrong at that moment and sends them once; it does not replay older history. If a Telegram group is converted to a supergroup, its chat ID changes; the journal then names the new ID, and `infraguard-alerts setup` fixes it.

### Web panel (Master 0.4.9 and later, opt-in)

The panel is installed only when asked: options after `./install-master.sh` go to the installer unchanged, and it refuses any it does not know. Without `--with-panel` the installation is exactly as before.

```bash
sudo MASTER_PACKAGE_URL="http://<package-server>:8001" \
     MASTER_PACKAGE_SHA256="<sha256 printed by build-master.sh>" \
     ./install-master.sh --with-panel \
         --panel-origin https://panel.example.com:8443 \
         --panel-tls-cert /root/panel.crt --panel-tls-key /root/panel.key
# Sign-in credentials: the password is asked for, never given as an option.
# hash-password writes a private root:root 0600 file; the panel reads it as
# infraguard-panel, so finish with its owner and mode and check it:
sudo python3 /usr/local/lib/infraguard-master/master/panel/app.py hash-password \
     --credentials /etc/infraguard-panel/credentials.json
sudo chown root:infraguard-panel /etc/infraguard-panel/credentials.json
sudo chmod 0640 /etc/infraguard-panel/credentials.json
sudo setpriv --reuid=infraguard-panel --regid=infraguard-panel --clear-groups --no-new-privs \
     test -r /etc/infraguard-panel/credentials.json && echo 'credentials readable by the panel'
sudo systemctl enable --now infraguard-panel.service    # when you are ready
```

| Option | Meaning |
|---|---|
| `--with-panel` | Provision the panel (account `infraguard-panel`, groups `infraguard-notify-read` and `infraguard-domain-read`, `/etc/infraguard-panel`, `/var/lib/infraguard-panel`, `/etc/infraguard-domains`, the unit and the alerts drop-in) |
| `--panel-origin URL` | The https origin browsers use; required the first time |
| `--panel-tls-cert FILE` / `--panel-tls-key FILE` | PEM pair, copied into `/etc/infraguard-panel`; required the first time, replaces the copies when given again |
| `--panel-listen ADDRESS` | Listen address of a new `panel.json` (default `127.0.0.1`, loopback only) |

- **Never started by the installer.** `infraguard-panel.service` is installed but not enabled or started; credentials are created with `hash-password` (passwords and tokens are never accepted as options).
- **Files the panel reads** (`panel.json`, `tls.key`, `credentials.json`) end as `root:infraguard-panel 0640` (`tls.crt` 0644), also when an earlier, hand-installed copy was root-only (0600): the installer opens each one as `infraguard-panel` before it finishes, and an unreadable one fails the installation and is named. Credentials or TLS files that an existing `panel.json` names elsewhere are used in place and never moved, re-owned or widened; they must not be under `/root`, `/home`, `/tmp`, `/var/tmp`, `/run/user`, `/etc/infraguard-master` or `/var/lib/infraguard-master` (the panel service cannot see those), and must be readable by `infraguard-panel`.
- **Reruns and upgrades** keep `panel.json`, the credentials and the TLS copies (contents unchanged). A different `--panel-origin` or `--panel-listen` is refused: edit `/etc/infraguard-panel/panel.json` instead. Stop a running panel before upgrading with `--with-panel`.
- **Existing preferences** from an earlier, hand-installed panel (its `domain_state_dir`, or `/var/lib/infraguard-master/domain-setup`) are moved to `/var/lib/infraguard-panel/domain-setup` with their journals, under their locks. A verified copy of the old store and its configuration is kept in `/var/lib/infraguard-master-installer/recovery/panel.*` (0700; remove it when no longer needed). The old store is deleted only if, under its locks again, it is unchanged since the copy; otherwise the installer warns and keeps it for you to reconcile. Ambiguous or colliding stores stop the installation before anything changes. Details: [Panel token isolation](architecture/panel-isolation.md).
- **Local domain probe.** The panel saves domains to `/etc/infraguard-domains/domains.json`. A probe on the same host reads it after `sudo ./install-probe.sh install --domains-dir /etc/infraguard-domains` (its account joins `infraguard-domain-read`). A probe on another host is not changed.
- **Failure** rolls the whole Master installation back, panel files, owners and modes included; created accounts and groups, the old store and the backup under `/var/lib/infraguard-master-installer/recovery/` are kept.
- **SELinux** (AlmaLinux, enforcing): the installer restores the default file contexts on the panel paths and adds no policy. Checked on an AlmaLinux 10.3 enforcing guest: installation, migration and rollback, start, sign-in and saves work with default labels and no AVC denials. The panel runs as `unconfined_service_t`, so SELinux does not confine it; token isolation comes from file permissions and the unit sandbox. AlmaLinux 9 was not checked. Keep SELinux enforcing and check `ausearch -m avc -ts recent` after starting the panel.
- **Verify** as root: `setpriv --reuid=infraguard-panel --regid=infraguard-panel --groups=infraguard-operator --bounding-set=-all --no-new-privs python3 -I /usr/local/lib/infraguard-master/master/panel/isolation.py` prints `isolation check passed`.

## Deployment Principles

Do not manually extract production packages, copy production files, locate installers inside extracted archives, or restart the package HTTP servers.

## Master Receiver Service

InfraGuard v0.3.0 uses the Master receiver under systemd in the integration lab.

Service:

```bash
systemctl status infraguard-master.service

## The Master accepts Agent messages at:
https://<master-host>:8444/api/v1/messages (TLS), and http://<master-host>:8080/api/v1/messages only while MASTER_PLAIN_HTTP=yes
## Deployment Verification

After building:

```bash
ls -lh packaging/dist/
ls -lh packaging/dist-master/
```

Expected Agent distribution:

```text
infraguard-agent-0.3.0.tar.gz
install-agent.sh
```

Expected Master distribution:

```text
infraguard-master-0.3.0.tar.gz
install-master.sh
```

The HTTP package servers should return `200 OK` for the published bootstrap and package artifacts.
## Agent Installer Recovery

The Agent installer protects existing software and external runtime files during upgrades.

Recovery covers:
- Previous Agent software directory.
- Agent runtime configuration.
- Agent systemd service definition.
- Time-sync runtime script and systemd definition.
- Original Agent service activation and enablement state.

Recovery uses a private, root-owned directory and validates manifests and SHA-256 checksums before restoration.

Failed installations preserve recovery evidence for investigation.

The installer does not roll back pre-transaction host preparation operations such as Chrony configuration or package installation.

A successful controlled same-version Agent upgrade has been verified on the Ubuntu lab VM. Real failure-injection rollback remains a separate acceptance requirement.

## Master Installer Transaction and Recovery

InfraGuard Master v0.3.0 supports transactional installation
and same-version upgrades.

### Transaction Protection

- Previous Master software is backed up before replacement.
- External time-sync runtime files and systemd units are backed up.
- Existing Master configuration and persistent state are preserved.
- Original systemd service activation and enablement states are recorded.
- Installation failures trigger coordinated rollback.
- Failed recovery preserves diagnostic evidence for investigation.
- Successful transactions clean up their own temporary recovery artifacts.

### Package Integrity

- The bootstrap requires a trusted MASTER_PACKAGE_SHA256.
- The archive is verified before extraction or execution.
- The checksum is passed to the main installer.
- The main installer independently verifies its downloaded archive.
- Unsafe archive paths, symlinks, duplicate entries and version
  mismatches are rejected.

The expected checksum must come from a trusted release record,
not from the same untrusted HTTP download.

### Verification — November 12, 2026

- 72/72 local regression assertions passed across six suites.
- Master v0.3.0 same-version upgrade completed successfully.
- Master systemd service remained active and enabled after upgrade.
- Agent-to-Master HTTP communication resumed successfully.
- Eight diagnostic categories remained available.
- Diagnostic history continued updating after the upgrade.
- Existing recovery snapshots and independent backup were preserved.

Live rollback failure-injection on a disposable VM remains pending.
## Future Deployment Hardening

Future enhancements may include  signed release metadata, HTTPS package transport, release channels, version selection, automated upgrade orchestration, deployment health verification, and service management.
