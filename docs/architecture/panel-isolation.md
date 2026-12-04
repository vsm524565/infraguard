# Panel token isolation (Phase C)

Goal: the panel web process can never read the alerting bot token
(`/etc/infraguard-master/alerting.conf`, root:infraguard-master 0640) or the
alert engine's state (`/var/lib/infraguard-master/alerts/`: outbox, commit
records, `channel-status.json`). It gets runtime evidence only through the
operator API projection (B2, `GET /api/v1/operator/alerting/status`).

The panel is still unpackaged. This change adds the startup check, two
templates and this contract. It creates no account or group, changes no
host permission, and installs or starts no unit. `packaging/manifests/master.files`
is unchanged.

| File | Role |
|---|---|
| `master/panel/isolation.py` | The startup check, plus `python3 master/panel/isolation.py` for host verification |
| `master/panel/app.py` | `serve` calls `isolation.enforce()` before it reads its configuration |
| `packaging/panel/infraguard-panel.service` | Unit template |
| `packaging/panel/infraguard-alerts.service.d/notifications.conf` | Drop-in template for the alert engine |
| `tests/test_panel_isolation.py` | Logic, real EACCES, namespace and template tests |

## Startup check

`app.py serve` runs `isolation.enforce()` first: before the configuration,
credentials or TLS key are read and before the socket is bound. `hash-password`
does not run it. The check stops at the first failure. It prints
`panel: isolation check failed: <code> (<detail>)` to stderr and exits 2.
On success it prints `panel: isolation check passed`. The detail is an errno
name, a layout entry name or a fixed path, and never file contents.

There is no bypass. `enforce()` takes no arguments and always checks the
production layout. The module reads no environment variable and parses no
options. Tests call `check(layout(etc, var_lib))` directly.

| Step | Passes when | Failure codes |
|---|---|---|
| 1. Identity | No real, effective or saved uid is 0. The effective account is exactly `infraguard-panel` and all three uids are its uid. No real, effective, saved, supplementary or account-primary gid is `infraguard-master`, and the account is not listed in that group. `CapEff`, `CapPrm` and `CapAmb` in `/proc/self/status` are all zero | `root_identity`, `identity_unresolved` (failed account or group lookup), `wrong_account`, `master_group_member`, `capabilities_present`, `capabilities_unresolved` |
| 2. Token | `os.open(token, O_RDONLY\|O_NONBLOCK\|O_NOCTTY\|O_CLOEXEC)` fails with **EACCES**. Links are followed, because the probe asks what this process could open | `token_readable` (the open succeeded; the fd is closed at once and nothing is read), `token_missing` (ENOENT, including a dangling link), `token_check_failed` (EPERM, ELOOP, ENOTDIR, EIO, any other errno) |
| 3. Secondary | The same probe of `alerts/` and `alerts/channel-status.json` fails with EACCES or ENOENT. ENOENT is allowed because the Master state directory may live elsewhere | `alerts_accessible`, `status_accessible`, `alerts_check_failed`, `status_check_failed` |
| 4. Layout | `lstat` (links refused) of each entry below. Type, owner, group and mode are checked; a file must have exactly one link. Missing optional files are allowed | `layout_missing`, `layout_invalid`, `layout_inconclusive`, `identity_unresolved` |
| 5. ACLs | No `system.posix_acl_access` entry beyond user::, group:: and other::, and no `system.posix_acl_default` at all. Checked on every parent of `/etc` and `/var/lib` (`/` included), on `/etc/infraguard-master`, on `/var/lib/infraguard-master` (may be absent) and on every layout entry | `acl_extended`, `acl_default`, `acl_unsupported` (no xattr or ACL support), `acl_inconclusive` (EACCES, a missing required path, a malformed value) |

Unexpected types: a FIFO token does not block (O_NONBLOCK) and fails as
`token_readable`. A directory that opens fails the same way. A socket fails
as `token_check_failed`. Layout entries that are links, the wrong type or
hard-linked fail as `layout_invalid`.

## Identity and access

| Account | Unit groups | Purpose |
|---|---|---|
| `infraguard-panel` (system, nologin, primary group `infraguard-panel`) | `SupplementaryGroups=infraguard-operator` in the panel unit only | Web process |
| `infraguard-master` (existing) | The alerts drop-in adds `infraguard-notify-read` for the alerts unit only | Alert engine; the operator API runs as the same user without this group |
| `infraguard-notify-read` (new group, no members) | — | Read and traverse access to the preferences store |

Host group memberships: none for `infraguard-panel`. Groups are granted per
unit, so the operator API never gets `infraguard-notify-read`.

| Path | Owner:group mode | Panel | Alerts | Operator API |
|---|---|---|---|---|
| `/etc/infraguard-master/` | infraguard-master:infraguard-master 0750 (unchanged) | EACCES | read | read |
| `…/alerting.conf` | root:infraguard-master 0640 (unchanged) | EACCES | read | read |
| `/var/lib/infraguard-master/` incl. `alerts/` | unchanged | EACCES | read/write | as today |
| `/run/infraguard-operator/operator.sock` | unchanged | connect (unit group) | — | owner |
| `/etc/infraguard-panel/` | root:infraguard-panel 0750 | read | EACCES | EACCES |
| `…/panel.json`, `…/credentials.json`, `…/tls.key` | root:infraguard-panel 0640; the certificate may be 0644 | read | EACCES | EACCES |
| `/var/lib/infraguard-panel/` | infraguard-panel:infraguard-notify-read 0710 | owner | traverse | EACCES |
| `…/domain-setup/` | infraguard-panel:infraguard-notify-read 0710 | owner | traverse | EACCES |
| `…/domain-setup.lock` | infraguard-panel:infraguard-panel 0600 or stricter | read/write | EACCES | EACCES |
| `…/domain-setup-audit.jsonl` | infraguard-panel:infraguard-panel 0640 or stricter | read/write | EACCES | EACCES |
| `…/domain-setup/notifications/` | infraguard-panel:infraguard-notify-read **2750** (setgid) | read/write | read, list | EACCES |
| `…/domain-notifications.json` | infraguard-panel:infraguard-notify-read 0640 (exact) | read/write | read | EACCES |
| `…/notifications.lock` | infraguard-panel:infraguard-notify-read 0600 or stricter | read/write | EACCES | EACCES |
| `…/notifications-audit.jsonl` | infraguard-panel:infraguard-notify-read 0640 or stricter | read/write | read | EACCES |

- **Writers.** The panel is the only writer of `domain-setup/`. The alerts
  drop-in also sets `ReadOnlyPaths=-/var/lib/infraguard-panel`. No directory
  is writable by both.
- **Inherited group.** The setgid bit gives new files in `notifications/`,
  including the atomic-save temporary file before its rename, the
  `infraguard-notify-read` group. `domain_notifications.py` is unchanged:
  it creates `notifications/` at 0750 only when the directory is missing.
  Provisioning must therefore create it first. A store directory created by
  the panel fails the check as `layout_invalid`.
- **Why groups and not ACLs.** A group survives atomic renames and backups.
  It is visible in `ls`, and a `chmod` does not silently change it through
  an ACL mask. Extended and default ACLs on this layout and its parents are
  therefore refused.

## Unit template hardening

`infraguard-panel.service` sets:
- **Identity:** `User`/`Group=infraguard-panel`, `SupplementaryGroups=infraguard-operator`,
  `NoNewPrivileges`, an empty `CapabilityBoundingSet=` and `AmbientCapabilities=`.
- **Restart:** `RestartPreventExitStatus=2`, so a failed check is not restarted in a loop.
- **File system:** `UMask=0027`, `ProtectSystem=strict`, with
  `ReadWritePaths=/var/lib/infraguard-panel/domain-setup` and
  `-/etc/infraguard-panel/domains` (the domain configuration directory;
  its path is still to be decided, see GAPS).
  `InaccessiblePaths=-/etc/infraguard-master -/var/lib/infraguard-master`,
  `ProtectHome`, `PrivateTmp`, `PrivateDevices`.
- **Kernel and processes:** `ProtectKernelTunables`, `ProtectKernelModules`,
  `ProtectKernelLogs`, `ProtectControlGroups`, `ProtectClock`,
  `ProtectHostname`, `ProtectProc=invisible`.
- **Network:** `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6`.
- **Other restrictions:** `RestrictNamespaces`, `RestrictRealtime`, `RestrictSUIDSGID`,
  `LockPersonality`, `MemoryDenyWriteExecute`, `SystemCallArchitectures=native`,
  `SystemCallFilter=@system-service`, `KeyringMode=private`, `RemoveIPC`.

`InaccessiblePaths` is defense in depth, not proof. Inside the unit it
makes the token probe answer EACCES whatever the host permissions are. The
underlying DAC isolation must therefore be verified outside the unit,
under the same identity (next section). `PrivateUsers` is not used, because
it would break the operator socket's group check.

## Provisioning (for Vivek; not run by any installer or test)

```sh
groupadd --system infraguard-panel
useradd --system --gid infraguard-panel --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin infraguard-panel
groupadd --system infraguard-notify-read
install -d -o root -g infraguard-panel -m 0750 /etc/infraguard-panel
install -d -o infraguard-panel -g infraguard-notify-read -m 0710 \
        /var/lib/infraguard-panel /var/lib/infraguard-panel/domain-setup
install -d -o infraguard-panel -g infraguard-notify-read -m 2750 \
        /var/lib/infraguard-panel/domain-setup/notifications
# credentials: hash-password as root, then chown root:infraguard-panel, chmod 0640
```

Install the templates as `/etc/systemd/system/infraguard-panel.service` and
`/etc/systemd/system/infraguard-alerts.service.d/notifications.conf`. Set
`domain_state_dir` in `panel.json` to `/var/lib/infraguard-panel/domain-setup`.

## Host verification (read-only)

```sh
id infraguard-panel                     # no infraguard-master
getent group infraguard-master          # infraguard-panel not listed
setpriv --reuid=infraguard-panel --regid=infraguard-panel \
        --groups=infraguard-operator --bounding-set=-all --no-new-privs \
        /usr/bin/python3 -I /usr/local/lib/infraguard-master/master/panel/isolation.py
getfacl -p /etc/infraguard-master /var/lib/infraguard-panel/domain-setup/notifications
systemd-analyze security infraguard-panel.service
```

Run as root, the `setpriv` line checks the DAC layout outside the unit's
`InaccessiblePaths`. It exits 0 and prints `isolation check passed` only
when everything above holds.

## Tests and limits

`python3 -m unittest tests.test_panel_isolation -v`:
- **Logic:** errno, ACL and layout mapping with patched calls. It proves
  the decision logic only.
- **Real EACCES as the unprivileged runner:** a 0000 file and a 0000
  directory. Skipped when the tests run as root.
- **Namespace:** `unshare --map-auto --map-root-user --mount` with a
  bind-mounted passwd and group, and `setpriv` for each identity. The
  kernel enforces DAC and ACLs. It covers:
  - 24 check scenarios (identity, token, links, FIFO, secondary, ACL, layout);
  - the access matrix for panel, alerts, operator API and an outsider;
  - each identity's effective uids, gids, groups and capabilities;
  - the unpatched production check.

  When the tools, subordinate ids or user namespaces are missing, the class
  is skipped with the reason.
- **Templates:** directive assertions and `systemd-analyze verify`, offline.

What the tests do not prove: the namespace runs on tmpfs, with no systemd,
SELinux or AppArmor and no real host accounts. Real-host behaviour depends
on provisioning and is confirmed by the host verification above.
